"""Deterministic Send-to-Build Package compiler & server-side validator (Phase 6).

Replaces the old 40-line / 4,000-character truncation limits with a complete,
SHA-256 digest-pinned manifest separating Side A (Base Template to preserve)
from Side B (Page Content changes), plus DESIGN.md tokens, ERD bindings,
Value/Workflow chains, and fail-closed server validation.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from distr.core.planning.design_contract import validate_design_contract


_MENTION_RE = re.compile(r"@(layer|page|table):([A-Za-z0-9_.-]+)")


def compute_package_digest(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest over the build package body (excluding the digest field itself)."""
    body = {k: v for k, v in payload.items() if k != "revision_digest"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compile_build_package(
    *,
    page_id: str,
    route: str,
    parent_route: str = "/",
    roles: list[str] | None = None,
    template_name: str = "site-shell",
    side_a_preserve: list[str] | None = None,
    changes: dict[str, list[dict[str, Any]]] | None = None,
    design_tokens: dict[str, Any] | None = None,
    erd_bindings: list[dict[str, str]] | None = None,
    value_flow: dict[str, Any] | None = None,
    element_notes: list[dict[str, str]] | None = None,
    allowed_files: list[str] | None = None,
    acceptance_tests: list[str] | None = None,
    source_revision: str = "",
    unsaved_edits: bool = False,
) -> dict[str, Any]:
    """Assemble a complete, untruncated, digest-pinned Build Package for a Development agent."""
    pkg: dict[str, Any] = {
        "schema_version": 1,
        "page_id": str(page_id or "").strip(),
        "route": str(route or "").strip(),
        "parent_route": str(parent_route or "/").strip(),
        "roles": list(roles or ["public"]),
        "double_sided": {
            "side_a_template": str(template_name or "none").strip(),
            "side_a_preserve": list(side_a_preserve or []),
            "side_b_changes": {
                "existing_preserved": list((changes or {}).get("existing_preserved") or []),
                "added": list((changes or {}).get("added") or []),
                "edited": list((changes or {}).get("edited") or []),
                "removed": list((changes or {}).get("removed") or []),
            },
        },
        "design_contract": design_tokens or {},
        "erd_bindings": list(erd_bindings or []),
        "value_flow": value_flow or {"nodes": [], "wires": []},
        "element_notes": list(element_notes or []),
        "allowed_files": list(allowed_files or []),
        "acceptance_tests": list(acceptance_tests or []),
        "source_revision": str(source_revision or "").strip(),
        "unsaved_edits": bool(unsaved_edits),
    }
    pkg["revision_digest"] = compute_package_digest(pkg)
    return pkg


def validate_build_package(
    package: dict[str, Any],
    *,
    expected_digest: str | None = None,
    current_source_revision: str | None = None,
    known_erd_tables: set[str] | None = None,
    known_pages: set[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed server-side validation for a Send-to-Build package."""
    errors: list[str] = []
    if not isinstance(package, dict):
        return {"ok": False, "errors": ["Package must be a JSON object."]}

    if package.get("unsaved_edits"):
        errors.append("Resolve or save unsaved edits before sending to build.")

    if not package.get("page_id") or not package.get("route"):
        errors.append("Package must include non-empty page_id and route.")

    computed = compute_package_digest(package)
    claimed = str(package.get("revision_digest") or "")
    if not claimed or claimed != computed:
        errors.append("Revision digest mismatch: package integrity check failed.")
    if expected_digest and expected_digest != computed:
        errors.append("Expected digest does not match package revision_digest.")

    if current_source_revision and package.get("source_revision") and package["source_revision"] != current_source_revision:
        errors.append("Stale source revision: page source changed since this design revision was captured.")

    # Validate DESIGN.md tokens when present
    if package.get("design_contract"):
        contract_check = validate_design_contract(package["design_contract"])
        if not contract_check["ok"]:
            for finding in contract_check["findings"]:
                if finding["severity"] == "error":
                    errors.append(f"DESIGN.md error ({finding['path']}): {finding['message']}")

    # Validate @mentions in element notes
    erd_set = {t.lower() for t in (known_erd_tables or set())}
    page_set = {p.lower() for p in (known_pages or set())}
    for note in package.get("element_notes") or []:
        text = str(note.get("spec") or note.get("text") or "") if isinstance(note, dict) else str(note)
        for kind, target in _MENTION_RE.findall(text):
            if kind == "table" and erd_set:
                tbl = target.split(".")[0].lower()
                if tbl not in erd_set:
                    errors.append(f"Unresolved @table mention: @table:{target}")
            elif kind == "page" and page_set and target.lower() not in page_set:
                errors.append(f"Unresolved @page mention: @page:{target}")

    return {"ok": len(errors) == 0, "errors": errors, "digest": computed}
