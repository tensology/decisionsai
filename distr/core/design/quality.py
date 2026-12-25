"""Unified Planning Page Quality Auditor: DESIGN.md gate + W3C ARIA / GOV.UK a11y + Anti-Slop craft.

Pure stdlib HTML parser (zero third-party runtime dependencies). Evaluates any
Planning-generated or edited HTML page before it can be marked ready to ship.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .gate import evaluate_design_gate

_PLACEHOLDER_RE = re.compile(
    r"(?i)\b(lorem ipsum|dolor sit amet|acme corp|todo:\s*replace|placeholder text|coming soon\.\.\.)\b"
)


class _QualityHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_lang = False
        self.has_title = False
        self.has_main = False
        self.has_viewport = False
        self.headings: list[int] = []
        self.inline_style_count = 0
        self.a11y_findings: list[dict[str, Any]] = []
        self.anti_slop_findings: list[dict[str, Any]] = []
        self._in_title = False
        self._title_text: list[str] = []
        self._in_button = False
        self._button_has_name = False
        self._button_line = 0
        self._label_fors: set[str] = set()
        self._in_label = False
        self._inputs: list[tuple[int, dict[str, str], bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        line = self.getpos()[0]

        if "style" in amap and amap["style"].strip():
            self.inline_style_count += 1

        if t == "html" and amap.get("lang", "").strip():
            self.has_lang = True
        elif t == "title":
            self._in_title = True
        elif t == "main" or amap.get("role", "").lower() == "main":
            self.has_main = True
        elif t == "meta" and amap.get("name", "").lower() == "viewport":
            self.has_viewport = True
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.headings.append(int(t[1]))
        elif t == "img":
            if "alt" not in amap:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "img_missing_alt",
                    "line": line,
                    "message": "<img> is missing an alt attribute (use alt=\"\" for decorative images).",
                })
        elif t == "label":
            self._in_label = True
            if amap.get("for", "").strip():
                self._label_fors.add(amap["for"].strip())
        elif t in ("input", "select", "textarea"):
            if amap.get("type", "").lower() not in ("hidden", "submit", "button", "reset"):
                self._inputs.append((line, amap, self._in_label))
        elif t == "button":
            self._in_button = True
            self._button_line = line
            self._button_has_name = bool(
                amap.get("aria-label", "").strip()
                or amap.get("aria-labelledby", "").strip()
                or amap.get("title", "").strip()
            )
        elif t in ("div", "span") and "onclick" in amap and amap.get("role", "").lower() not in ("button", "link"):
            self.a11y_findings.append({
                "severity": "error",
                "code": "clickable_non_interactive",
                "line": line,
                "message": f"<{t} onclick=...> is not keyboard-accessible; use a native <button> or <a>.",
            })

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            if "".join(self._title_text).strip():
                self.has_title = True
        elif t == "label":
            self._in_label = False
        elif t == "button":
            if self._in_button and not self._button_has_name:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "button_missing_name",
                    "line": self._button_line,
                    "message": "<button> has no visible text or aria-label.",
                })
            self._in_button = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_text.append(data)
        if self._in_button and data.strip():
            self._button_has_name = True

    def finalize(self, raw_html: str) -> None:
        is_full_doc = "<html" in raw_html.lower() or "<!doctype" in raw_html.lower()
        if is_full_doc:
            if not self.has_lang:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "html_missing_lang",
                    "line": 1,
                    "message": "Document <html> element is missing a lang attribute.",
                })
            if not self.has_title:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "missing_title",
                    "line": 1,
                    "message": "Document is missing a non-empty <title>.",
                })
            if not self.has_viewport:
                self.a11y_findings.append({
                    "severity": "warning",
                    "code": "missing_viewport",
                    "line": 1,
                    "message": "Document is missing a responsive <meta name=\"viewport\"> tag.",
                })
            if not self.has_main:
                self.a11y_findings.append({
                    "severity": "warning",
                    "code": "missing_main_landmark",
                    "line": 1,
                    "message": "Document has no <main> landmark.",
                })

        # Heading hierarchy (no skipped levels like h1 -> h3; no multiple h1)
        if self.headings.count(1) > 1:
            self.anti_slop_findings.append({
                "severity": "warning",
                "code": "multiple_h1",
                "message": f"Found {self.headings.count(1)} <h1> headings; a page should have one primary <h1>.",
            })
        for prev, curr in zip(self.headings, self.headings[1:]):
            if curr > prev + 1:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "skipped_heading_level",
                    "message": f"Heading level jumped from <h{prev}> to <h{curr}>.",
                })

        # Unlabeled inputs
        for line, amap, wrapped in self._inputs:
            has_label = (
                wrapped
                or bool(amap.get("aria-label", "").strip())
                or bool(amap.get("aria-labelledby", "").strip())
                or (amap.get("id", "").strip() in self._label_fors)
            )
            if not has_label:
                self.a11y_findings.append({
                    "severity": "error",
                    "code": "input_missing_label",
                    "line": line,
                    "message": "Form control has no associated <label>, aria-label, or aria-labelledby.",
                })

        # Anti-slop checks
        for match in _PLACEHOLDER_RE.finditer(raw_html):
            self.anti_slop_findings.append({
                "severity": "error",
                "code": "placeholder_copy",
                "message": f"Placeholder/slop copy found: {match.group(0)!r}. Replace with real domain copy.",
            })
        if self.inline_style_count > 12:
            self.anti_slop_findings.append({
                "severity": "warning",
                "code": "inline_style_sprawl",
                "message": f"Found {self.inline_style_count} inline style attributes; move shared styles to DESIGN.md tokens/CSS.",
            })


def audit_planning_html(
    html: str,
    *,
    design_md_path: str | Path = "design/DESIGN.md",
    project_root: str | Path | None = None,
    receipt: bool = False,
) -> dict[str, Any]:
    """Run unified DESIGN.md token gate + W3C ARIA/GOV.UK a11y + Anti-Slop audit on HTML."""
    gate = evaluate_design_gate(
        html,
        design_md_path=design_md_path,
        project_root=project_root,
        changed_path="planning-page.html",
        receipt=receipt,
    )
    parser = _QualityHTMLParser()
    parser.feed(html or "")
    parser.finalize(html or "")

    a11y_errors = [f for f in parser.a11y_findings if f.get("severity") == "error"]
    slop_errors = [f for f in parser.anti_slop_findings if f.get("severity") == "error"]
    gate_errors = [f for f in (gate.get("findings") or []) if f.get("severity") == "error"]
    all_warnings = (
        [f for f in parser.a11y_findings if f.get("severity") == "warning"]
        + [f for f in parser.anti_slop_findings if f.get("severity") == "warning"]
    )

    total_errors = len(a11y_errors) + len(slop_errors) + len(gate_errors)
    score = max(0, 100 - (total_errors * 15) - (len(all_warnings) * 4))
    ok = total_errors == 0

    return {
        "ok": ok,
        "score": score,
        "error_count": total_errors,
        "warning_count": len(all_warnings),
        "design_gate": {
            "ok": bool(gate.get("ok")),
            "error_count": len(gate_errors),
            "findings": gate.get("findings") or [],
        },
        "a11y": {
            "ok": len(a11y_errors) == 0,
            "error_count": len(a11y_errors),
            "findings": parser.a11y_findings,
        },
        "anti_slop": {
            "ok": len(slop_errors) == 0,
            "error_count": len(slop_errors),
            "findings": parser.anti_slop_findings,
        },
    }
