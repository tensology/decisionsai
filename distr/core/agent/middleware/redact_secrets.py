"""Middleware: strip secrets/credentials from every tool response."""

from __future__ import annotations

from typing import Any

from distr.core.mcp_server.response import redact_secrets

from .base import CallContext, Middleware


class RedactSecrets(Middleware):
    name = "redact_secrets"

    def post(self, ctx: CallContext, result: dict[str, Any]) -> dict[str, Any]:
        text = str(result.get("text") or "")
        redacted = redact_secrets(text)
        if redacted != text:
            ctx.meta["redacted"] = True
        result["text"] = redacted
        return result
