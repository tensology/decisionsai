"""Middleware: bounded reflection-retry for read-only tools that failed."""

from __future__ import annotations

from typing import Any

from .base import CallContext, Middleware


class ReflectRetry(Middleware):
    name = "reflect_retry"

    def should_retry(self, ctx: CallContext, result: dict[str, Any], attempt: int) -> bool:
        if not result.get("is_error"):
            return False
        if not ctx.read_only:
            return False  # never retry mutating tools automatically
        if attempt >= ctx.max_attempts:
            return False
        reflections = ctx.meta.setdefault("reflections", [])
        reflections.append({"attempt": attempt, "error": str(result.get("text") or "")[:200]})
        return True

    def post(self, ctx: CallContext, result: dict[str, Any]) -> dict[str, Any]:
        if ctx.retries:
            ctx.meta["retries"] = ctx.retries
        return result
