"""Middleware: append a receipt line for every tool call."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .base import CallContext, Middleware

_MAX_RECEIPT_BYTES = 1024 * 1024
_KEEP_LINES = 2000


def receipts_path() -> Path:
    override = (os.environ.get("DECISIONS_MW_RECEIPTS") or "").strip()
    if override:
        return Path(override)
    try:
        from distr.core.paths import TMP_DIR

        base = Path(TMP_DIR)
    except Exception:
        import tempfile

        base = Path(tempfile.gettempdir())
    return base / "middleware_receipts.jsonl"


class RecordReceipt(Middleware):
    name = "record_receipt"

    def post(self, ctx: CallContext, result: dict):
        text = str(result.get("text") or "")
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": ctx.tool,
            "ok": not bool(result.get("is_error")),
            "bytes": len(text.encode("utf-8")),
            "attempts": ctx.meta.get("attempts"),
            "retries": ctx.retries,
            "duration_ms": ctx.meta.get("duration_ms"),
            "truncated": bool(ctx.meta.get("truncated")),
            "redacted": bool(ctx.meta.get("redacted")),
            "context_filtered": bool(ctx.meta.get("context_filtered")),
            "middlewares": list(ctx.executed),
        }
        try:
            from distr.core.state_store.recorder import capture_tool_call

            capture_tool_call(ctx.tool, ctx.args, result, ok=not bool(result.get("is_error")),
                              duration_ms=float(ctx.meta.get("duration_ms") or 0.0), retries=ctx.retries)
        except Exception:
            pass
        path = ctx.receipt_path or receipts_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
            _rotate(path)
            ctx.meta["receipt_path"] = str(path)
        except OSError:
            pass
        return result


def _rotate(path: Path) -> None:
    try:
        if path.stat().st_size <= _MAX_RECEIPT_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        path.write_text("\n".join(lines[-_KEEP_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        return
