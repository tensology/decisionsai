"""Tool-call middleware chain (single call path for MCP tool invocations).

Order (pre):  call_integrity -> [invoke] -> reflect_retry (retry decision)
Post order:   redact_secrets -> context_filter -> clip_output -> record_receipt

Every middleware records ``<name>:pre`` / ``<name>:post`` in ``ctx.executed`` so
telemetry and tests can prove the chain ran exactly once per call.
"""

from __future__ import annotations

import os
import time
from typing import Any

from .base import CallContext, Invoke, Middleware
from .call_integrity import CallIntegrity
from .clip_output import ClipOutput
from .context_filter import ContextFilter
from .record_receipt import RecordReceipt, receipts_path
from .redact_secrets import RedactSecrets
from .reflect_retry import ReflectRetry

ENV_CHAIN = "DECISIONS_TOOL_MIDDLEWARE"

__all__ = [
    "CallContext",
    "Middleware",
    "chain_enabled",
    "default_chain",
    "receipts_path",
    "run_chain",
]


def chain_enabled() -> bool:
    raw = (os.environ.get(ENV_CHAIN) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def default_chain() -> list[Middleware]:
    return [
        CallIntegrity(),
        ReflectRetry(),
        RedactSecrets(),
        ContextFilter(),
        ClipOutput(),
        RecordReceipt(),
    ]


def run_chain(ctx: CallContext, invoke: Invoke, *, chain: list[Middleware] | None = None) -> dict[str, Any]:
    """Run ``invoke`` inside the middleware chain. Returns ``{text, is_error}``."""
    middlewares = list(chain) if chain is not None else default_chain()

    for mw in middlewares:
        ctx.executed.append(f"{mw.name}:pre")
        denial = mw.pre(ctx)
        if denial is not None:
            ctx.executed.append("denied")
            ctx.meta.setdefault("denied_by", mw.name)
            return denial

    started = time.perf_counter()
    attempt = 0
    result: dict[str, Any] = {"text": "", "is_error": False}
    while True:
        attempt += 1
        result = invoke(ctx)
        if not isinstance(result, dict):
            result = {"text": str(result), "is_error": False}
        result.setdefault("is_error", False)
        result.setdefault("text", "")
        retry = False
        for mw in middlewares:
            if mw.should_retry(ctx, result, attempt):
                retry = True
                break
        if retry and attempt < ctx.max_attempts:
            ctx.retries += 1
            continue
        break

    ctx.meta["attempts"] = attempt
    ctx.meta["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 2)

    for mw in middlewares:
        ctx.executed.append(f"{mw.name}:post")
        result = mw.post(ctx, result)
    return result


def middleware_names() -> list[str]:
    return [mw.name for mw in default_chain()]
