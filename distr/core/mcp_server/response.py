"""MCP response engineering: token budgets, clipping with fetch handles, redaction.

Every tool response is bounded. When a payload exceeds the tool's ``maxBytes``
budget the full text is stored behind a handle and the caller receives a
``truncated: true`` envelope it can recover with ``decisions_fetch(handle)``.
Secrets are redacted before anything leaves the server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 8192
PREVIEW_BYTES = 1200

_SECRET_PATTERNS = (
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"), "[REDACTED_OPENAI_KEY]"),
    (re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[\"']?[A-Za-z0-9._\-]{16,}[\"']?"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(token\s*[:=]\s*)[\"']?[A-Za-z0-9._\-]{16,}[\"']?"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(password\s*[:=]\s*)[\"']?[^\s\"']{6,}[\"']?"), r"\1[REDACTED]"),
)


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


# ------------------------------------------------------------------ fetch store


def _store_dir() -> Path:
    override = (os.environ.get("DECISIONS_MCP_FETCH_DIR") or "").strip()
    if override:
        base = Path(override)
    else:
        try:
            from distr.core.paths import TMP_DIR

            base = Path(TMP_DIR)
        except Exception:
            import tempfile

            base = Path(tempfile.gettempdir())
    return base / "mcp_fetch"


MAX_STORES = 200
MAX_STORE_BYTES = 4 * 1024 * 1024


def store_payload(text: str) -> str:
    """Persist a full payload and return its handle (content-addressed)."""
    handles = _store_dir()
    handles.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    path = handles / f"{digest}.txt"
    try:
        path.write_text(text, encoding="utf-8")
        path.touch()
        _prune(handles)
    except OSError:
        pass
    return digest


def fetch_payload(handle: str) -> str | None:
    handle = re.sub(r"[^a-f0-9]", "", str(handle or "").lower())
    if not handle:
        return None
    path = _store_dir() / f"{handle}.txt"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _prune(directory: Path) -> None:
    try:
        files = sorted(directory.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in files[MAX_STORES:]:
        try:
            old.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ rendering


def _json_text(payload: Any) -> str:
    return json.dumps(payload, default=str)


def truncate_text(text: str, budget: int, *, preview: int = PREVIEW_BYTES) -> tuple[str, dict[str, Any] | None]:
    """Structurally compress or clip ``text`` to ``budget`` bytes. Returns (text, envelope-or-None)."""
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text, None

    from .compress import compress_text

    handle = store_payload(text)
    compressed, strategy = compress_text(text, budget)
    comp_bytes = compressed.encode("utf-8")

    # If structural compression reduced the payload and fits within budget, return it cleanly.
    if strategy != "head_tail" and len(comp_bytes) < len(raw):
        savings_pct = round((1.0 - (len(comp_bytes) / max(1, len(raw)))) * 100.0, 1)
        envelope: dict[str, Any] = {
            "truncated": True,
            "compressed": True,
            "strategy": strategy,
            "handle": handle,
            "bytes": len(raw),
            "compressed_bytes": len(comp_bytes),
            "savings_pct": savings_pct,
            "content": compressed,
            "note": "call decisions_fetch(handle) for the full payload",
        }
        envelope_text = _json_text(envelope)
        if len(envelope_text.encode("utf-8")) <= budget:
            return envelope_text, envelope
        # Still larger than budget: trim the compressed signal rather than raw noise.
        work_raw = comp_bytes
    else:
        work_raw = raw

    preview_bytes = max(64, min(preview, budget // 3))
    head = work_raw[:preview_bytes].decode("utf-8", errors="ignore")
    tail = work_raw[-preview_bytes:].decode("utf-8", errors="ignore")
    envelope = {
        "truncated": True,
        "compressed": strategy != "head_tail",
        "strategy": strategy,
        "handle": handle,
        "bytes": len(raw),
        "preview_head": head,
        "preview_tail": tail,
        "note": "call decisions_fetch(handle) for the full payload",
    }
    envelope_text = _json_text(envelope)
    # Guarantee the envelope itself fits the budget.
    while len(envelope_text.encode("utf-8")) > budget and preview_bytes > 64:
        preview_bytes = preview_bytes // 2
        envelope["preview_head"] = work_raw[:preview_bytes].decode("utf-8", errors="ignore")
        envelope["preview_tail"] = work_raw[-preview_bytes:].decode("utf-8", errors="ignore")
        envelope_text = _json_text(envelope)
    return envelope_text, envelope


def render_result(
    payload: Any,
    *,
    max_bytes: int | None = None,
    fmt: str = "json",
    redact: bool = True,
) -> str:
    """Render a tool payload under a byte budget, with redaction and clipping."""
    budget = int(max_bytes or DEFAULT_MAX_BYTES)
    if fmt == "markdown":
        text = format_markdown(payload)
    elif isinstance(payload, str):
        text = payload
    else:
        text = _json_text(payload)
    if redact:
        text = redact_secrets(text)
    clipped, _envelope = truncate_text(text, budget)
    return clipped


def format_markdown(payload: Any, *, depth: int = 0) -> str:
    """Small markdown rendering for agent-facing responses."""
    if isinstance(payload, dict):
        lines: list[str] = []
        for key, value in payload.items():
            if isinstance(value, (dict, list)):
                lines.append(f"{'#' * min(depth + 2, 6)} {key}")
                lines.append(format_markdown(value, depth=depth + 1))
            else:
                lines.append(f"- **{key}**: {value}")
        return "\n".join(line for line in lines if line)
    if isinstance(payload, list):
        return "\n".join(f"- {format_markdown(item, depth=depth + 1) if isinstance(item, (dict, list)) else item}"
                         for item in payload)
    return str(payload)


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (~4 bytes/token) used for telemetry only."""
    return max(1, len(text.encode("utf-8")) // 4)


def telemetry_record(tool: str, text: str, started: float) -> dict[str, Any]:
    return {
        "tool": tool,
        "bytes": len(text.encode("utf-8")),
        "est_tokens": estimate_tokens(text),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
    }
