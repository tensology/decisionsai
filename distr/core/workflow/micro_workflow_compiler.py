"""Phase 6: Self-Compiling Micro-Workflows and Per-Stage Latency Telemetry.

Tracks per-stage pipeline latencies and completed ticket patterns. When a
project sees ``min_occurrences`` (default 3) similar resolved tickets with
``hindrance_score == 0`` and zero rework, automatically compiles a fast-path
``MicroWorkflowSpec`` with pre-bound target files, test commands, and reply
templates so repeat requests execute in a single fast pass.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import threading
from typing import Any, Iterable

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "been", "will",
    "please", "thanks", "thank", "can", "you", "our", "your", "into", "onto",
})
_WORD_RE = re.compile(r"[a-zA-Z0-9_]{3,}")

_lock = threading.Lock()
_stage_events: list[dict[str, Any]] = []
_pattern_history: dict[str, list[dict[str, Any]]] = {}
_promoted_specs: dict[str, dict[str, Any]] = {}


@dataclass
class MicroWorkflowSpec:
    pattern_key: str
    project_id: int
    name: str
    target_files: list[str] = field(default_factory=list)
    test_commands: list[str] = field(default_factory=list)
    reply_template: str = ""
    occurrences: int = 0
    avg_wall_seconds: float = 0.0
    single_session_fast_path: bool = True
    compiled_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def record_stage_latency(
    *,
    run_id: int | None,
    stage: str,
    duration_ms: float,
    project_id: int | None = None,
    rework: bool = False,
) -> dict[str, Any]:
    """Record one pipeline stage timing (intake_to_thread, thread_to_edit, edit_to_proof, proof_to_reply)."""
    entry = {
        "run_id": run_id,
        "project_id": project_id,
        "stage": str(stage or "").strip(),
        "duration_ms": round(max(0.0, float(duration_ms)), 2),
        "rework": bool(rework),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    with _lock:
        _stage_events.append(entry)
    return entry


def stage_latency_summary(*, project_id: int | None = None) -> dict[str, Any]:
    """Aggregate per-stage average/p95 latencies and rework rate."""
    with _lock:
        rows = [
            r for r in _stage_events
            if project_id is None or r.get("project_id") == project_id
        ]
    by_stage: dict[str, list[float]] = {}
    rework_count = 0
    for row in rows:
        by_stage.setdefault(row["stage"], []).append(float(row["duration_ms"]))
        if row.get("rework"):
            rework_count += 1

    stages: dict[str, dict[str, Any]] = {}
    for stage, vals in sorted(by_stage.items()):
        ordered = sorted(vals)
        p95_idx = min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))
        stages[stage] = {
            "count": len(ordered),
            "avg_ms": round(sum(ordered) / len(ordered), 2),
            "p95_ms": round(ordered[p95_idx], 2),
        }
    return {
        "total_events": len(rows),
        "rework_events": rework_count,
        "rework_rate": round(rework_count / len(rows), 4) if rows else 0.0,
        "stages": stages,
    }


def compute_pattern_key(
    *,
    project_id: int,
    files_changed: Iterable[str],
    title: str = "",
) -> str:
    """Compute a stable signature clustering repeat tickets touching the same surface."""
    norm_files = sorted({str(Path(f)).strip().lower() for f in files_changed if str(f or "").strip()})
    if norm_files:
        # Cluster by parent dir + file stem so repeat edits to the same module group together
        surface = ",".join(norm_files[:3])
        return f"p{int(project_id)}:files:{surface}"
    words = [
        w.lower() for w in _WORD_RE.findall(str(title or ""))
        if w.lower() not in _STOPWORDS
    ][:4]
    return f"p{int(project_id)}:title:{'-'.join(words) or 'general'}"


def record_completed_ticket_pattern(
    *,
    project_id: int,
    title: str,
    files_changed: Iterable[str] = (),
    test_commands: Iterable[str] = (),
    reply_template: str = "",
    wall_seconds: float = 0.0,
    hindrance_score: int = 0,
    rework: bool = False,
) -> dict[str, Any]:
    """Record a completed run for pattern promotion analysis."""
    files = sorted({str(f).strip() for f in files_changed if str(f or "").strip()})
    tests = sorted({str(t).strip() for t in test_commands if str(t or "").strip()})
    key = compute_pattern_key(project_id=int(project_id), files_changed=files, title=title)
    record = {
        "pattern_key": key,
        "project_id": int(project_id),
        "title": str(title or "").strip(),
        "files_changed": files,
        "test_commands": tests,
        "reply_template": str(reply_template or "").strip(),
        "wall_seconds": max(0.0, float(wall_seconds)),
        "hindrance_score": int(hindrance_score),
        "rework": bool(rework),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    with _lock:
        _pattern_history.setdefault(key, []).append(record)
    return record


def find_promotable_micro_workflows(
    *,
    project_id: int | None = None,
    min_occurrences: int = 3,
    auto_promote: bool = False,
) -> list[dict[str, Any]]:
    """Return compiled MicroWorkflowSpecs for repeat zero-hindrance, zero-rework patterns."""
    threshold = max(1, int(min_occurrences))
    compiled: list[dict[str, Any]] = []
    with _lock:
        items = list(_pattern_history.items())
    for key, records in items:
        if project_id is not None and records and records[0]["project_id"] != int(project_id):
            continue
        clean = [r for r in records if r["hindrance_score"] == 0 and not r["rework"]]
        if len(clean) < threshold or any(r["rework"] for r in records[-threshold:]):
            continue
        all_files = sorted({f for r in clean for f in r["files_changed"]})
        all_tests = sorted({t for r in clean for t in r["test_commands"]})
        avg_wall = round(sum(r["wall_seconds"] for r in clean) / len(clean), 2)
        template = next((r["reply_template"] for r in reversed(clean) if r["reply_template"]), "")
        spec = MicroWorkflowSpec(
            pattern_key=key,
            project_id=clean[0]["project_id"],
            name=f"Fast path: {clean[-1]['title'][:60]}",
            target_files=all_files[:8],
            test_commands=all_tests[:4],
            reply_template=template,
            occurrences=len(clean),
            avg_wall_seconds=avg_wall,
            single_session_fast_path=True,
            compiled_at=datetime.now(timezone.utc).isoformat(),
        ).to_dict()
        compiled.append(spec)
        if auto_promote:
            with _lock:
                _promoted_specs[key] = spec
    return compiled


def match_micro_workflow(
    *,
    project_id: int,
    title: str = "",
    candidate_files: Iterable[str] = (),
) -> dict[str, Any] | None:
    """Match an incoming ticket against promoted fast-path micro-workflows."""
    cand_set = {str(Path(f)).strip().lower() for f in candidate_files if str(f or "").strip()}
    key = compute_pattern_key(project_id=int(project_id), files_changed=cand_set, title=title)
    with _lock:
        if key in _promoted_specs:
            return dict(_promoted_specs[key])
        if cand_set:
            for spec in _promoted_specs.values():
                if spec["project_id"] != int(project_id):
                    continue
                target_set = {str(Path(f)).strip().lower() for f in spec.get("target_files") or []}
                if target_set and (cand_set & target_set):
                    return dict(spec)
    return None


def clear_micro_workflow_state_for_tests() -> None:
    with _lock:
        _stage_events.clear()
        _pattern_history.clear()
        _promoted_specs.clear()
