"""Tool-call middleware base types."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class CallContext:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    schema: dict[str, Any] | None = None
    read_only: bool = True
    max_bytes: int = 8192
    max_rows: int = 100
    max_attempts: int = 2  # total attempts including the first (=> 1 bounded retry)
    receipt_path: Path | None = None
    executed: list[str] = field(default_factory=list)
    retries: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


class Middleware:
    name = "middleware"

    def pre(self, ctx: CallContext) -> dict[str, Any] | None:
        """Return a denial result ``{text, is_error: True}`` to short-circuit."""
        return None

    def post(self, ctx: CallContext, result: dict[str, Any]) -> dict[str, Any]:
        return result

    def should_retry(self, ctx: CallContext, result: dict[str, Any], attempt: int) -> bool:
        return False


Invoke = Callable[[CallContext], dict[str, Any]]
