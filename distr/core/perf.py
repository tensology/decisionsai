"""Lightweight local performance spans for hot DecisionsAI flows.

Disabled by default and under pytest unless ``DECISIONS_PERF_TRACE=1`` is set.
Events are appended as JSONL to ``DECISIONS_PERF_DIR/perf_trace.jsonl`` (or the
telemetry directory) so they never contaminate queue metrics.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_LOCK = threading.Lock()


def perf_enabled() -> bool:
    raw = os.environ.get("DECISIONS_PERF_TRACE", "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return not bool(os.environ.get("PYTEST_CURRENT_TEST"))


def perf_trace_path() -> Path:
    explicit_dir = os.environ.get("DECISIONS_PERF_DIR", "").strip()
    if explicit_dir:
        return Path(explicit_dir).expanduser() / "perf_trace.jsonl"
    from distr.core.workflow.queue_metrics import telemetry_dir

    return telemetry_dir() / "perf_trace.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextmanager
def span(name: str, **fields: Any) -> Iterator[None]:
    if not perf_enabled():
        yield
        return
    started = time.perf_counter()
    error = ""
    try:
        yield
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        try:
            payload = {
                "ts": _now_iso(), "name": str(name or "span")[:120],
                "duration_ms": duration_ms, **fields,
            }
            if error:
                payload["error"] = error
            path = perf_trace_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with _LOCK:
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass


def measure(name: str, fn, **fields: Any):
    with span(name, **fields):
        return fn()


def load_spans(*, limit: int | None = None) -> list[dict[str, Any]]:
    path = perf_trace_path()
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        return []
    return rows[-int(limit):] if limit else rows


def summarize_spans(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    rows = rows if rows is not None else load_spans()
    buckets: dict[str, list[float]] = {}
    for row in rows:
        name = str(row.get("name") or "span")
        value = row.get("duration_ms")
        if isinstance(value, (int, float)):
            buckets.setdefault(name, []).append(float(value))
    summary: dict[str, Any] = {}
    for name, values in sorted(buckets.items()):
        ordered = sorted(values)
        count = len(ordered)
        summary[name] = {
            "count": count,
            "p50_ms": round(ordered[int((count - 1) * 0.5)], 3),
            "p95_ms": round(ordered[int((count - 1) * 0.95)], 3),
            "max_ms": round(ordered[-1], 3),
            "avg_ms": round(sum(ordered) / count, 3),
        }
    return {"spans": summary, "count": len(rows)}
