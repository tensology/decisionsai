"""Efficiency grading for behavioural evals (tokens, tool calls, latency, retries, bytes).

Sits beside correctness: an eval can pass its behaviour assertions and still be
flagged for being wasteful. Budgets are per-eval (set in the eval spec) and pooled
in the suite summary that feeds the release scorecard.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class CallRecord:
    tool: str
    args_digest: str = ""
    bytes: int = 0
    duration_ms: float = 0.0
    ok: bool = True
    retries: int = 0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args_digest": self.args_digest,
            "bytes": self.bytes,
            "duration_ms": self.duration_ms,
            "ok": self.ok,
            "retries": self.retries,
            "note": self.note,
        }


def _payload_bytes(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    try:
        return len(json.dumps(value, default=str).encode("utf-8"))
    except Exception:
        return len(str(value).encode("utf-8"))


@dataclass
class Trace:
    """Ordered record of tool calls made inside one eval."""

    calls: list[CallRecord] = field(default_factory=list)

    def record(self, tool: str, args: Any, fn: Callable[[], Any], *, ok: bool | Callable[[Any], bool] = True,
               retries: int = 0, note: str = "") -> Any:
        started = time.perf_counter()
        value = fn()
        elapsed = round((time.perf_counter() - started) * 1000.0, 2)
        passed = ok(value) if callable(ok) else bool(ok)
        digest = hashlib.sha1(json.dumps(args, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
        self.calls.append(
            CallRecord(tool=tool, args_digest=digest, bytes=_payload_bytes(value),
                       duration_ms=elapsed, ok=passed, retries=int(retries), note=note)
        )
        return value

    def record_manual(self, tool: str, args: Any = None, *, payload: Any = None, duration_ms: float = 0.0,
                      ok: bool = True, retries: int = 0, note: str = "") -> dict[str, Any]:
        digest = hashlib.sha1(json.dumps(args, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
        record = CallRecord(tool=tool, args_digest=digest, bytes=_payload_bytes(payload),
                            duration_ms=round(duration_ms, 2), ok=ok, retries=retries, note=note)
        self.calls.append(record)
        return record.to_dict()

    def names(self) -> list[str]:
        return [c.tool for c in self.calls]

    @property
    def tool_calls(self) -> int:
        return len(self.calls)

    @property
    def total_bytes(self) -> int:
        return sum(c.bytes for c in self.calls)

    @property
    def est_tokens(self) -> int:
        return max(1, self.total_bytes // 4) if self.calls else 0

    @property
    def latency_ms(self) -> float:
        return round(sum(c.duration_ms for c in self.calls), 2)

    @property
    def retries(self) -> int:
        return sum(c.retries for c in self.calls)

    def to_list(self) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self.calls]


def grade_efficiency(
    trace: Trace,
    *,
    max_calls: int | None = None,
    max_bytes: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Grade a trace against optional budgets. Score is 1.0 when fully within budget."""
    over: list[str] = []
    if max_calls is not None and trace.tool_calls > max_calls:
        over.append(f"tool_calls {trace.tool_calls} > {max_calls}")
    if max_bytes is not None and trace.total_bytes > max_bytes:
        over.append(f"bytes {trace.total_bytes} > {max_bytes}")
    if max_tokens is not None and trace.est_tokens > max_tokens:
        over.append(f"est_tokens {trace.est_tokens} > {max_tokens}")
    return {
        "tool_calls": trace.tool_calls,
        "bytes": trace.total_bytes,
        "est_tokens": trace.est_tokens,
        "latency_ms": trace.latency_ms,
        "retries": trace.retries,
        "within_budget": not over,
        "over_budget": over,
        "score": 1.0 if not over else max(0.0, round(1.0 - 0.25 * len(over), 2)),
    }


def summarise_efficiency(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate efficiency metrics across eval outcomes."""
    tool_calls = sum(int((o.get("efficiency") or {}).get("tool_calls") or 0) for o in outcomes)
    total_bytes = sum(int((o.get("efficiency") or {}).get("bytes") or 0) for o in outcomes)
    latency = sum(float((o.get("efficiency") or {}).get("latency_ms") or 0.0) for o in outcomes)
    retries = sum(int((o.get("efficiency") or {}).get("retries") or 0) for o in outcomes)
    over = sum(1 for o in outcomes if (o.get("efficiency") or {}).get("within_budget") is False)
    scored = [o for o in outcomes if o.get("efficiency")]
    scores = [float(o["efficiency"].get("score") or 0.0) for o in scored]
    return {
        "tool_calls": tool_calls,
        "bytes": total_bytes,
        "est_tokens": max(1, total_bytes // 4) if total_bytes else 0,
        "latency_ms": round(latency, 2),
        "retries": retries,
        "over_budget_evals": over,
        "evals_scored": len(scored),
        "efficiency_score": round(sum(scores) / len(scores), 4) if scores else None,
    }
