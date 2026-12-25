"""Design gate: completion blocked when UI changes invent colours outside DESIGN.md."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .lint import lint_text, studio_contract_findings
from .tokens import is_colour, normalise_space, parse_design_md

_COLOUR_LIT_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|oklch\([^)]*\)")
_COLOUR_CONTEXT_RE = re.compile(r"(?:color|background|border|outline|fill|stroke|--[a-z0-9-]+)\s*[:=]\s*([^;\"'}\n]+)", re.I)
_ALLOWED_SUFFIX = re.compile(r"\.(?:html?|css|scss|less|jsx?|tsx?|vue|svelte)$", re.I)


def _canonical_colour(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().lower())


def design_allowed_colours(design_text: str) -> set[str]:
    allowed: set[str] = set()
    front, _body, _err = parse_design_md(design_text)["front"], None, None
    if isinstance(front, dict):
        colours = front.get("colors") if isinstance(front.get("colors"), dict) else {}
        stack: list[Any] = list(colours.values())
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                stack.extend(value.values())
            elif isinstance(value, str) and is_colour(value):
                allowed.add(_canonical_colour(value))
        studio = front.get("studio") if isinstance(front.get("studio"), dict) else {}
        for value in studio.values():
            if is_colour(value):
                allowed.add(_canonical_colour(value))
        components = front.get("components") if isinstance(front.get("components"), dict) else {}
        for comp in components.values():
            if isinstance(comp, dict):
                for prop in ("backgroundColor", "textColor"):
                    value = comp.get(prop)
                    if isinstance(value, str) and is_colour(value):
                        allowed.add(_canonical_colour(value))
    # colour literals in prose/components of the DESIGN.md itself are also allowed
    for literal in _COLOUR_LIT_RE.findall(design_text or ""):
        allowed.add(_canonical_colour(literal))
    return allowed


def changed_colors_findings(changed_text: str, design_text: str) -> list[dict[str, Any]]:
    """Find colour literals in changed UI code that are not part of DESIGN.md."""
    allowed = design_allowed_colours(design_text)
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(str(changed_text or "").splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("//", "#", "/*", "*", "--")) and "--" not in stripped[:3]:
            # comment line (keep CSS custom property definitions in scope)
            if not re.search(r"(?:color|background|border|--[a-z0-9-]+)\s*[:=]", stripped, re.I):
                continue
        coloured = bool(_COLOUR_CONTEXT_RE.search(line)) or bool(re.search(r"style=|color:|background", line, re.I))
        for literal in _COLOUR_LIT_RE.findall(line):
            canonical = _canonical_colour(literal)
            if canonical in allowed:
                continue
            if not coloured and len(literal) < 7:
                continue  # ignore short hex-looking ids/hashes outside colour context
            findings.append({
                "severity": "error",
                "path": f"line {line_no}",
                "code": "off_contract_color",
                "message": f"colour {literal} is not in DESIGN.md; reuse an existing token instead of inventing one",
            })
    return findings


def evaluate_design_gate(
    changed_text: str,
    design_md_path: str | Path = "design/DESIGN.md",
    *,
    project_root: str | Path | None = None,
    changed_path: str = "changed-ui",
    work_item_id: str = "",
    receipt: bool = True,
) -> dict[str, Any]:
    """UI completion gate: DESIGN.md lint clean + studio contract + no invented colours."""
    design_path = Path(design_md_path)
    if not design_path.is_absolute():
        base = Path(project_root) if project_root else Path(__file__).resolve().parents[3]
        design_path = base / design_path
    design_text = design_path.read_text(encoding="utf-8")
    lint_result = lint_text(design_text)
    findings: list[dict[str, Any]] = list(lint_result["findings"])
    studio_findings = studio_contract_findings(project_root or design_path.parent, design_path)
    findings.extend(studio_findings)
    colour_findings = changed_colors_findings(changed_text, design_text)
    findings.extend(colour_findings)
    errors = [f for f in findings if f.get("severity") == "error"]
    ok = not errors
    reasons = [
        (f"[{f.get('code')}] {f.get('path')}: {f.get('message')}" if f.get("code")
         else f"{f.get('path')}: {f.get('message')}")
        for f in errors
    ]
    evidence_item: dict[str, Any] | None = None
    try:
        from distr.core.trust.evidence import build_evidence_item

        evidence_item = build_evidence_item(
            claim="ui design gate (DESIGN.md contract)",
            kind="design_gate",
            passed=ok,
            command=f"design gate {changed_path}",
            output=("; ".join(reasons) or "no off-contract tokens")[:600],
        )
    except Exception:
        evidence_item = None
    receipt_id = ""
    if receipt:
        try:
            from distr.core.trust.receipts import append_receipt

            row = append_receipt("design_gate", {
                "changed_path": changed_path,
                "design_md": str(design_path),
                "ok": ok,
                "error_count": len(errors),
                "findings": errors[:20],
                "evidence": evidence_item,
            }, work_item_id=work_item_id)
            receipt_id = str((row or {}).get("receipt_id") or "")
        except Exception:
            receipt_id = ""
    return {
        "ok": ok,
        "reasons": reasons,
        "findings": findings,
        "errors": len(errors),
        "changed_colour_findings": colour_findings,
        "lint": lint_result["summary"],
        "studio_findings": len(studio_findings),
        "evidence_item": evidence_item,
        "receipt_id": receipt_id,
    }


def summarise_gate(result: dict[str, Any]) -> str:
    if result.get("ok"):
        return "design gate PASS: no off-contract design tokens"
    return "design gate BLOCKED: " + "; ".join(result.get("reasons") or ["design violations"])
