"""Middleware: trim oversized list payloads to a row budget."""

from __future__ import annotations

import json
from typing import Any

from .base import CallContext, Middleware


class ContextFilter(Middleware):
    name = "context_filter"

    def post(self, ctx: CallContext, result: dict[str, Any]) -> dict[str, Any]:
        text = str(result.get("text") or "")
        if len(text) < 512 or not text.lstrip().startswith(("{", "[")):
            return result
        try:
            payload = json.loads(text)
        except Exception:
            return result
        limit = max(1, int(ctx.max_rows or 100))
        changed = False
        if isinstance(payload, dict):
            for key, value in list(payload.items()):
                if isinstance(value, list) and len(value) > limit:
                    payload[key] = value[:limit]
                    payload[f"{key}_omitted"] = len(value) - limit
                    changed = True
        elif isinstance(payload, list) and len(payload) > limit:
            payload = {"items": payload[:limit], "items_omitted": len(payload) - limit}
            changed = True
        if changed:
            ctx.meta["context_filtered"] = True
            result["text"] = json.dumps(payload, default=str)
        return result
