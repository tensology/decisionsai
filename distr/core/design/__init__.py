"""DecisionsAI DESIGN.md contract: tokens, lint, diff, export, fix, gate, capture."""

from .tokens import (
    extract_studio_tokens,
    flatten_tokens,
    generate_design_md,
    parse_design_md,
    resolve_references,
)
from .lint import lint_design_md, lint_text, studio_contract_findings
from .diff import diff_design_md
from .export import export_all, export_css_vars, export_dtcg, export_tailwind, validate_exports
from .fix import fix_design_md
from .gate import evaluate_design_gate, changed_colors_findings
from .capture import (
    attach_visual_diff,
    capture_chain,
    design_md_from_html,
    extract_static_html,
    visual_diff,
)

__all__ = [
    "attach_visual_diff",
    "capture_chain",
    "changed_colors_findings",
    "design_md_from_html",
    "diff_design_md",
    "evaluate_design_gate",
    "export_all",
    "export_css_vars",
    "export_dtcg",
    "export_tailwind",
    "extract_static_html",
    "extract_studio_tokens",
    "fix_design_md",
    "flatten_tokens",
    "generate_design_md",
    "lint_design_md",
    "lint_text",
    "parse_design_md",
    "resolve_references",
    "studio_contract_findings",
    "validate_exports",
    "visual_diff",
]
