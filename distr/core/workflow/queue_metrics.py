"""Local append-only telemetry for the Development work queue and chunk lanes.

Events are JSONL under ``DECISIONS_TELEMETRY_DIR`` or
``${DECISIONS_DB_DIR:-~/.decisions}/telemetry/queue_metrics.jsonl``. Under
pytest the writer is a no-op unless DECISIONS_TELEMETRY_DIR is explicitly set,
so ordinary tests never touch the real ~/.decisions store.
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_CACHE_LOCK = threading.RLock()
_event_cache: dict[str, Any] = {
    "path": "", "inode": None, "offset": 0, "mtime_ns": 0, "events": [],
    "hits": 0, "reads": 0,
}
_snapshot_cache: dict[str, Any] = {"key": None, "value": None, "hits": 0, "builds": 0}
_telemetry_generation = 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def telemetry_dir() -> Path:
    explicit = os.environ.get("DECISIONS_TELEMETRY_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("DECISIONS_DB_DIR", "").strip() or os.path.expanduser("~/.decisions")
    return Path(base).expanduser() / "telemetry"


def metrics_path() -> Path:
    return telemetry_dir() / "queue_metrics.jsonl"


def _enabled() -> bool:
    if os.environ.get("DECISIONS_TELEMETRY_DIR", "").strip():
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def parse_ts(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def seconds_since(value: Any, *, now: float | None = None) -> float | None:
    start = parse_ts(value)
    if start is None:
        return None
    return round(max(0.0, (now if now is not None else datetime.now(timezone.utc).timestamp()) - start), 3)


def record_event(event_type: str, **fields: Any) -> None:
    """Append one telemetry event. Never raises."""
    if not _enabled():
        return
    try:
        payload = {"ts": _now_iso(), "event": str(event_type or "")[:80], **fields}
        path = metrics_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with _LOCK:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        global _telemetry_generation
        with _CACHE_LOCK:
            _telemetry_generation += 1
    except Exception:
        pass


def cache_stats() -> dict[str, int]:
    with _CACHE_LOCK:
        return {
            "event_hits": int(_event_cache.get("hits") or 0),
            "event_reads": int(_event_cache.get("reads") or 0),
            "cached_events": len(_event_cache.get("events") or []),
            "snapshot_hits": int(_snapshot_cache.get("hits") or 0),
            "snapshot_builds": int(_snapshot_cache.get("builds") or 0),
        }


def _load_events_uncached(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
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
                events.append(row)
    except OSError:
        return []
    return events


def _incremental_events(path: Path) -> list[dict[str, Any]]:
    global _event_cache
    try:
        stat = path.stat()
    except OSError:
        return []
    path_text = str(path)
    inode = (stat.st_dev, stat.st_ino)
    with _CACHE_LOCK:
        cached = _event_cache
        reset = (
            cached.get("path") != path_text
            or cached.get("inode") != inode
            or stat.st_size < int(cached.get("offset") or 0)
            or (stat.st_size == int(cached.get("offset") or 0)
                and stat.st_mtime_ns != int(cached.get("mtime_ns") or 0))
            or int(cached.get("offset") or 0) == 0
        )
        if not reset and stat.st_size == int(cached.get("offset") or 0):
            cached["hits"] = int(cached.get("hits") or 0) + 1
            return cached["events"]
        offset = 0 if reset else int(cached.get("offset") or 0)
        events = [] if reset else list(cached.get("events") or [])
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
    except OSError:
        return events if not reset else []
    if not data:
        with _CACHE_LOCK:
            _event_cache.update({"path": path_text, "inode": inode, "offset": offset,
                                 "mtime_ns": stat.st_mtime_ns, "events": events})
        return events
    last_newline = data.rfind(b"\n")
    if last_newline < 0:
        with _CACHE_LOCK:
            _event_cache.update({"path": path_text, "inode": inode, "offset": offset,
                                 "mtime_ns": stat.st_mtime_ns, "events": events})
        return events
    complete = data[: last_newline + 1]
    offset += last_newline + 1
    for raw in complete.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            events.append(row)
    with _CACHE_LOCK:
        _event_cache.update({
            "path": path_text, "inode": inode, "offset": offset,
            "mtime_ns": stat.st_mtime_ns, "events": events,
            "reads": int(_event_cache.get("reads") or 0) + 1,
        })
    return events


def load_events(*, limit: int | None = None) -> list[dict[str, Any]]:
    path = metrics_path()
    if not path.is_file():
        return []
    events = _incremental_events(path)
    return events[-int(limit):] if limit else list(events)


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = max(0.0, min(1.0, fraction)) * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[int(position)], 3)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 3)


def _duration_stats(values: list[float]) -> dict[str, Any]:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and v >= 0]
    if not clean:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "avg": 0.0}
    return {
        "count": len(clean),
        "p50": _percentile(clean, 0.5),
        "p95": _percentile(clean, 0.95),
        "avg": round(sum(clean) / len(clean), 3),
    }


def _rate(group: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(group)
    passed = sum(1 for row in group if row.get("passed") is True)
    durations = [row.get("duration_seconds") for row in group if isinstance(row.get("duration_seconds"), (int, float))]
    return {
        "count": total,
        "success_rate": round(passed / total, 4) if total else 0.0,
        **({"avg_duration_seconds": round(sum(durations) / len(durations), 3)} if durations else {}),
    }


def _group(chunks: list[dict[str, Any]], key: str) -> dict[str, Any]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in chunks:
        value = str(row.get(key) or "unknown")
        buckets.setdefault(value, []).append(row)
    return {name: _rate(rows) for name, rows in sorted(buckets.items())}


def _first_pass_rate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    first = sum(1 for row in rows if row.get("first_pass") is True)
    return {
        "count": total,
        "first_pass": first,
        "first_pass_rate": round(first / total, 4) if total else 0.0,
        "rework_rate": round((total - first) / total, 4) if total else 0.0,
    }


def _first_pass_group(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        value = str(row.get(key) or "unknown")
        buckets.setdefault(value, []).append(row)
    return {name: _first_pass_rate(group) for name, group in sorted(buckets.items())}


def _turn_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    names = (
        "turn_received", "turn_ack_sent", "turn_response_ready",
        "turn_speech_cued", "turn_speech_started", "turn_speech_interrupted",
        "turn_speech_resumed", "turn_completed", "turn_superseded",
        "tts_overlap_detected", "response_lost",
    )
    counts = {name: sum(1 for row in events if row.get("event") == name) for name in names}

    def _seconds(event_name: str, field: str) -> dict[str, Any]:
        values = [
            float(row[field]) for row in events
            if row.get("event") == event_name and isinstance(row.get(field), (int, float))
        ]
        return _duration_stats(values)

    return {
        "received": counts["turn_received"],
        "acknowledged": counts["turn_ack_sent"],
        "response_ready": counts["turn_response_ready"],
        "speech_cued": counts["turn_speech_cued"],
        "speech_started": counts["turn_speech_started"],
        "speech_interrupted": counts["turn_speech_interrupted"],
        "speech_resumed": counts["turn_speech_resumed"],
        "completed": counts["turn_completed"],
        "superseded": counts["turn_superseded"],
        "overlaps": counts["tts_overlap_detected"],
        "responses_lost": counts["response_lost"],
        "time_to_ack_seconds": _seconds("turn_ack_sent", "seconds"),
        "time_to_response_seconds": _seconds("turn_response_ready", "seconds"),
        "time_to_speech_seconds": _seconds("turn_speech_started", "seconds"),
    }


def snapshot(*, limit: int = 5000) -> dict[str, Any]:
    """Aggregate SLO-style metrics from the local event ledger (cached by revision)."""
    path = metrics_path()
    try:
        stat = path.stat()
        signature = (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                     int(limit), _telemetry_generation)
    except OSError:
        signature = (str(path), 0, 0, 0, 0, int(limit), _telemetry_generation)
    with _CACHE_LOCK:
        if _snapshot_cache.get("key") == signature and _snapshot_cache.get("value") is not None:
            _snapshot_cache["hits"] = int(_snapshot_cache.get("hits") or 0) + 1
            return copy.deepcopy(_snapshot_cache["value"])
    events = load_events(limit=limit)
    queue_waits = [
        float(row["wait_seconds"])
        for row in events
        if row.get("event") == "queue_started" and isinstance(row.get("wait_seconds"), (int, float))
    ]
    chunks = [row for row in events if row.get("event") == "chunk_completed"]
    first_verified = [
        float(row["seconds"])
        for row in events
        if row.get("event") == "chunk_first_verified" and isinstance(row.get("seconds"), (int, float))
    ]
    done = [row for row in events if row.get("event") == "work_item_done"]
    first_pass_rows = [row for row in events if row.get("event") == "work_item_first_pass"]
    if not first_pass_rows:
        first_pass_rows = [row for row in done if "first_pass" in row]
    blocked = [row for row in events if row.get("event") == "work_item_blocked"]
    interrupts = [row for row in events if row.get("event") == "human_interrupt"]
    costs = [
        float(row["cost_usd"])
        for row in events
        if row.get("event") == "cost" and isinstance(row.get("cost_usd"), (int, float))
    ]
    clarifications_asked = [row for row in events if row.get("event") == "clarification_asked"]
    clarifications_answered = [row for row in events if row.get("event") == "clarification_answered"]
    readiness_rows = [row for row in events if row.get("event") == "readiness_evaluated"]
    recon_rows = [row for row in events if row.get("event") == "recon_completed"]
    review_rows = [row for row in events if row.get("event") == "review_completed"]
    candidate_rows = [row for row in events if row.get("event") == "candidate_evaluated"]
    passed_chunks = sum(1 for row in chunks if row.get("passed") is True)
    cost_per_verified = (
        round(sum(costs) / len(done), 6) if costs and done else None
    )
    readiness_decisions: dict[str, int] = {}
    for row in readiness_rows:
        decision = str(row.get("decision") or row.get("action") or "unknown")
        readiness_decisions[decision] = readiness_decisions.get(decision, 0) + 1
    recon_measured = [
        row for row in events
        if row.get("event") == "recon_hit_evaluated" and isinstance(row.get("hit"), bool)
    ]
    recon_hits = sum(
        1 for row in (recon_measured or recon_rows) if row.get("hit") is True
    )
    recon_with_hit = sum(1 for row in (recon_measured or recon_rows) if "hit" in row)
    review_passed = sum(1 for row in review_rows if row.get("passed") is True)
    candidate_passed = sum(1 for row in candidate_rows if row.get("passed") is True)
    candidate_costs = [
        float(row["cost_usd"])
        for row in candidate_rows
        if isinstance(row.get("cost_usd"), (int, float))
    ]
    result = {
        "queue_wait_seconds": _duration_stats(queue_waits),
        "chunks": {
            "total": len(chunks),
            "passed": passed_chunks,
            "success_rate": round(passed_chunks / len(chunks), 4) if chunks else 0.0,
            "duration_seconds": _duration_stats([
                row.get("duration_seconds") for row in chunks if isinstance(row.get("duration_seconds"), (int, float))
            ]),
            "by_complexity": _group(chunks, "complexity"),
            "by_tier": _group(chunks, "tier"),
            "by_model": _group(chunks, "model"),
        },
        "time_to_first_verified_chunk_seconds": _duration_stats(first_verified),
        "work_items": {
            "done": len(done),
            "blocked": len(blocked),
            "first_pass": _first_pass_rate(first_pass_rows),
            "by_altitude": _first_pass_group(first_pass_rows, "altitude"),
            "by_depth": _first_pass_group(first_pass_rows, "depth"),
            "by_route_tier": _first_pass_group(first_pass_rows, "route_tier"),
            "by_model": _first_pass_group(first_pass_rows, "model"),
            "by_project": _first_pass_group(first_pass_rows, "project_id"),
        },
        "human_interrupts": {
            "total": len(interrupts),
            "per_work_item": round(len(interrupts) / len(done), 3) if done else 0.0,
        },
        "clarifications": {
            "asked": len(clarifications_asked),
            "answered": len(clarifications_answered),
        },
        "readiness": {
            "evaluated": len(readiness_rows),
            "decisions": readiness_decisions,
            "overridden": sum(1 for row in readiness_rows if row.get("override") is True),
        },
        "recon": {
            "completed": len(recon_rows),
            "hit_rate": round(recon_hits / recon_with_hit, 4) if recon_with_hit else None,
            "avg_files": round(
                sum(float(row.get("affected_files") or 0) for row in recon_rows) / len(recon_rows), 3
            ) if recon_rows else 0.0,
        },
        "review": {
            "completed": len(review_rows),
            "passed": review_passed,
            "failed": len(review_rows) - review_passed,
            "pass_rate": round(review_passed / len(review_rows), 4) if review_rows else 0.0,
            "defects_found": sum(int(row.get("defects") or 0) for row in review_rows),
        },
        "candidates": {
            "evaluated": len(candidate_rows),
            "passed": candidate_passed,
            "selected": sum(1 for row in candidate_rows if row.get("selected") is True),
            "cost_usd": round(sum(candidate_costs), 6) if candidate_costs else 0.0,
        },
        "turns": _turn_summary(events),
        "cost": {
            "total_usd": round(sum(costs), 6) if costs else 0.0,
            "per_verified_change_usd": cost_per_verified,
        },
        "event_count": len(events),
    }
    with _CACHE_LOCK:
        _snapshot_cache["builds"] = int(_snapshot_cache.get("builds") or 0) + 1
        _snapshot_cache["key"] = signature
        _snapshot_cache["value"] = copy.deepcopy(result)
    return result
