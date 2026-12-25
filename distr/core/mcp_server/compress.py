"""Structural lossless-handle text compressor for oversized tool responses.

Pure stdlib implementation inspired by token-compression patterns (collapsing
boilerplate while preserving errors, diff hunks, JSON structure, and line
deduplication). Callers always keep a content-addressed fetch handle to the
exact unmodified payload so compression is 100% reversible.
"""

from __future__ import annotations

import json
import re
from typing import Any

_ERROR_LINE_RE = re.compile(
    r"(?i)(^FAILED\b|^ERROR\b|^E\s{2,}|Traceback \(most recent call last\)|"
    r"AssertionError|Exception:|Error:|^\s*File \".+\", line \d+|"
    r"short test summary info|^=+\s+\d+\s+(failed|passed|error))"
)
_DOTS_LINE_RE = re.compile(r"^[\.\sFEsxX]{10,}(\[\s*\d+%\])?$")


def _compress_diff(text: str) -> str:
    """Keep file headers, hunk headers, and +/- lines; trim long context runs."""
    out: list[str] = []
    ctx_run = 0
    for line in text.splitlines():
        if line.startswith(("diff --git ", "--- ", "+++ ", "@@ ", "new file", "deleted file", "rename ")):
            if ctx_run > 2:
                out.append(f"  ... ({ctx_run - 2} unchanged lines omitted)")
            ctx_run = 0
            out.append(line)
        elif line.startswith(("+", "-")):
            if ctx_run > 2:
                out.append(f"  ... ({ctx_run - 2} unchanged lines omitted)")
            ctx_run = 0
            out.append(line)
        else:
            ctx_run += 1
            if ctx_run <= 2:
                out.append(line)
    if ctx_run > 2:
        out.append(f"  ... ({ctx_run - 2} unchanged lines omitted)")
    return "\n".join(out)


def _compress_test_log(text: str) -> str:
    """Preserve every failure/traceback/summary line; collapse passing noise."""
    lines = text.splitlines()
    out: list[str] = []
    omitted = 0
    in_failure = False
    for idx, line in enumerate(lines):
        is_important = bool(_ERROR_LINE_RE.search(line))
        if line.startswith(("=== FAILURES ===", "___ ", "Traceback (most recent")):
            in_failure = True
        elif line.startswith(("=== warnings summary ===", "=== short test summary")):
            in_failure = line.startswith("=== short test summary")
        if is_important or in_failure or idx < 5 or idx >= len(lines) - 8:
            if omitted:
                out.append(f"... ({omitted} passing/verbose lines collapsed)")
                omitted = 0
            if not _DOTS_LINE_RE.match(line.strip()):
                out.append(line)
            else:
                omitted += 1
        else:
            omitted += 1
    if omitted:
        out.append(f"... ({omitted} passing/verbose lines collapsed)")
    return "\n".join(out)


def _compress_json(text: str, budget: int) -> str | None:
    """Compact JSON and summarize large arrays without breaking valid JSON."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None

    compact = json.dumps(data, separators=(",", ":"), default=str)
    if len(compact.encode("utf-8")) <= budget:
        return compact

    def shrink(obj: Any, depth: int = 0) -> Any:
        if isinstance(obj, list) and len(obj) > 6:
            head = [shrink(x, depth + 1) for x in obj[:3]]
            tail = [shrink(x, depth + 1) for x in obj[-2:]]
            return {
                "_compressed_list": True,
                "total_items": len(obj),
                "head": head,
                "omitted": len(obj) - 5,
                "tail": tail,
            }
        if isinstance(obj, dict) and depth < 4:
            return {k: shrink(v, depth + 1) for k, v in obj.items()}
        if isinstance(obj, str) and len(obj) > 300:
            return obj[:240] + f"... ({len(obj)} chars)"
        return obj

    return json.dumps(shrink(data), separators=(",", ":"), default=str)


def _dedupe_lines(text: str) -> str:
    """Collapse consecutive duplicate lines and long identical boilerplate runs."""
    lines = text.splitlines()
    if not lines:
        return text
    out: list[str] = []
    prev = lines[0]
    count = 1
    for line in lines[1:]:
        if line == prev:
            count += 1
        else:
            out.append(f"{prev} (x{count})" if count > 2 else "\n".join([prev] * count))
            prev = line
            count = 1
    out.append(f"{prev} (x{count})" if count > 2 else "\n".join([prev] * count))
    return "\n".join(out)


def compress_text(text: str, budget: int) -> tuple[str, str]:
    """Return ``(compressed_text, strategy)`` tuned to the detected content type."""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        js = _compress_json(text, budget)
        if js is not None and len(js.encode("utf-8")) < len(text.encode("utf-8")):
            return js, "json_structural"
    if "diff --git " in text or ("\n+++ " in text and "\n@@ " in text):
        return _compress_diff(text), "diff_hunks"
    if (
        "=== test session starts ===" in text
        or "=== FAILURES ===" in text
        or "Traceback (most recent call last):" in text
        or "PASSED [" in text
    ):
        return _compress_test_log(text), "test_log"
    deduped = _dedupe_lines(text)
    if len(deduped.encode("utf-8")) < int(len(text.encode("utf-8")) * 0.85):
        return deduped, "line_dedupe"
    return text, "head_tail"
