"""Safe DESIGN.md autofixes (trivial normalisations only)."""

from __future__ import annotations

import re
from typing import Any

_HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})\b")


def _normalise_hex(raw: str) -> str:
    text = raw.lower()
    if len(text) == 4:  # #rgb → #rrggbb
        return "#" + "".join(c * 2 for c in text[1:])
    return text


def fix_design_md(text: str) -> dict[str, Any]:
    """Normalise hex colours (lowercase 6-digit) and add px units to unitless rounded dimensions."""
    applied: list[dict[str, Any]] = []
    if not str(text or "").startswith("---"):
        return {"fixed_text": text, "changed": False, "applied": [], "frontmatter_valid_before": False,
                "frontmatter_valid_after": False}
    end = text.find("\n---", 3)
    if end == -1:
        return {"fixed_text": text, "changed": False, "applied": [], "frontmatter_valid_before": False,
                "frontmatter_valid_after": False}
    head = text[: end + 4]
    tail = text[end + 4:]

    def _hex_sub(match: re.Match[str]) -> str:
        raw = match.group(0)
        fixed = _normalise_hex(raw)
        if fixed != raw:
            applied.append({"rule": "hex_lowercase_expand", "before": raw, "after": fixed})
        return fixed

    head = _HEX_RE.sub(_hex_sub, head)

    fixed_lines: list[str] = []
    in_rounded = False
    for line in head.splitlines():
        if re.match(r"^rounded:\s*$", line):
            in_rounded = True
            fixed_lines.append(line)
            continue
        if re.match(r"^[a-zA-Z_\"$][^:]*:\s*$", line):
            in_rounded = line.startswith("rounded:")
        match = re.match(r"^(\s+[A-Za-z0-9_-]+\s*:\s*)([0-9]+)(\s*)$", line) if in_rounded else None
        if match:
            applied.append({"rule": "add_px_unit_rounded", "before": line.strip(),
                            "after": f"{match.group(1).strip()} {match.group(2)}px"})
            line = f"{match.group(1)}{match.group(2)}px{match.group(3)}"
        fixed_lines.append(line)
    new_head = "\n".join(fixed_lines) + ("\n" if head.endswith("\n") else "")
    out = new_head + tail
    from .tokens import split_frontmatter

    _front, _body, err_before = split_frontmatter(text)
    front_after, _body_after, err_after = split_frontmatter(out)
    return {
        "fixed_text": out,
        "changed": out != text,
        "applied": applied,
        "frontmatter_valid_before": err_before is None,
        "frontmatter_valid_after": err_after is None and front_after is not None,
    }
