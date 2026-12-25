"""Middleware: enforce the per-tool response byte budget with fetch handles."""

from __future__ import annotations

from typing import Any

from distr.core.mcp_server.response import truncate_text

from .base import CallContext, Middleware


class ClipOutput(Middleware):
    name = "clip_output"

    def post(self, ctx: CallContext, result: dict[str, Any]) -> dict[str, Any]:
        text = str(result.get("text") or "")
        clipped, envelope = truncate_text(text, max(128, int(ctx.max_bytes or 8192)))
        if envelope is not None:
            ctx.meta["truncated"] = True
            ctx.meta["handle"] = envelope.get("handle")
            if envelope.get("compressed"):
                ctx.meta["compressed"] = True
                ctx.meta["compression_strategy"] = envelope.get("strategy")
                if "savings_pct" in envelope:
                    ctx.meta["savings_pct"] = envelope["savings_pct"]
        result["text"] = clipped
        return result
