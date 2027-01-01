"""Phase 3 S4 RSI: One-Line Approval Queue & Auto-Watchdog Enrollment.

Manages pre-verified Layer 5 approval packets without touching git or auto-merging:
- list_pending_packets / show_packet: concise 3-line human summaries.
- discard_packet: marks discarded and writes negative memory so RSI never re-proposes it.
- enroll_approved_packet: enrolls a human-merged commit into merged_watch.jsonl for 7d drift checks.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from distr.core.mempalace.selfimprove.redact import redact
from distr.core.rsi.scheduler import DEFAULT_WATCH_FILE, enroll_merged_commit
from distr.core.rsi.watchdog import DEFAULT_NEGATIVE_MEMORY_PATH, DEFAULT_PACKETS_DIR


def _iter_packet_files(packets_dir: Path | str) -> list[tuple[Path, dict[str, Any]]]:
    d = Path(packets_dir)
    if not d.is_dir():
        return []
    out: list[tuple[Path, dict[str, Any]]] = []
    for p in sorted(d.glob("packet_*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and obj.get("benchmark_id"):
                out.append((p, obj))
        except Exception:
            continue
    return out


def _find_packet(benchmark_id: str, packets_dir: Path | str) -> tuple[Path, dict[str, Any]] | None:
    for p, obj in _iter_packet_files(packets_dir):
        if str(obj.get("benchmark_id")) == benchmark_id:
            return p, obj
    return None


def list_pending_packets(packets_dir: Path | str = DEFAULT_PACKETS_DIR) -> list[dict[str, Any]]:
    """Return compact summaries of all packets awaiting human review."""
    pending: list[dict[str, Any]] = []
    for p, obj in _iter_packet_files(packets_dir):
        status = str(obj.get("queue_status") or "pending")
        if status in {"discarded", "enrolled"}:
            continue
        if not obj.get("ready_for_approval"):
            continue
        pending.append(
            {
                "benchmark_id": str(obj["benchmark_id"]),
                "patch_fingerprint": str(obj.get("patch_fingerprint") or ""),
                "changed_files": list(obj.get("changed_files") or []),
                "call_reduction_pct": float(obj.get("call_reduction_pct") or 0.0),
                "latency_reduction_pct": float(obj.get("latency_reduction_pct") or 0.0),
                "packet_path": str(p),
            }
        )
    return pending


def show_packet(benchmark_id: str, *, packets_dir: Path | str = DEFAULT_PACKETS_DIR) -> dict[str, Any] | None:
    """Return a packet with a concise 3-line human review summary."""
    found = _find_packet(benchmark_id, packets_dir)
    if not found:
        return None
    p, obj = found
    files = ", ".join(obj.get("changed_files") or []) or "none"
    summary_lines = [
        f"Benchmark: {obj['benchmark_id']} (fingerprint={obj.get('patch_fingerprint', '')})",
        f"Impact: call_reduction={obj.get('call_reduction_pct', 0.0)}%, latency_reduction={obj.get('latency_reduction_pct', 0.0)}%",
        f"Files: {files}",
    ]
    return dict(obj, packet_path=str(p), summary_lines=summary_lines)


def discard_packet(
    benchmark_id: str,
    *,
    reason: str = "human_discarded",
    packets_dir: Path | str = DEFAULT_PACKETS_DIR,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Mark a packet discarded and record negative memory so RSI will not re-propose it."""
    found = _find_packet(benchmark_id, packets_dir)
    if not found:
        return {"ok": False, "status": "not_found", "benchmark_id": benchmark_id}
    p, obj = found
    fp = str(obj.get("patch_fingerprint") or "")
    if not dry_run:
        obj["queue_status"] = "discarded"
        obj["discard_reason"] = str(reason)
        obj["discarded_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        p.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        neg_entry = {
            "timestamp_utc": obj["discarded_at_utc"],
            "benchmark_id": benchmark_id,
            "patch_fingerprint": fp,
            "reasons": [str(reason)],
            "summary": redact(f"Human discarded RSI proposal for {benchmark_id} ({reason})"),
        }
        neg_p = Path(negative_memory_path)
        neg_p.parent.mkdir(parents=True, exist_ok=True)
        with neg_p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(neg_entry, sort_keys=True) + "\n")

    return {
        "ok": True,
        "status": "discarded",
        "benchmark_id": benchmark_id,
        "patch_fingerprint": fp,
        "dry_run": bool(dry_run),
    }


def enroll_approved_packet(
    benchmark_id: str,
    *,
    merged_commit: str,
    packets_dir: Path | str = DEFAULT_PACKETS_DIR,
    watch_file: Path | str = DEFAULT_WATCH_FILE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Mark a human-merged packet enrolled and add it to the 7-day drift watch list."""
    found = _find_packet(benchmark_id, packets_dir)
    if not found:
        return {"ok": False, "status": "not_found", "benchmark_id": benchmark_id}
    p, obj = found
    fp = str(obj.get("patch_fingerprint") or "")
    cand_sc = (obj.get("before_after") or {}).get("candidate") or {}
    watch_rec = None
    if not dry_run:
        obj["queue_status"] = "enrolled"
        obj["merged_commit"] = str(merged_commit)
        obj["enrolled_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        p.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        watch_rec = enroll_merged_commit(
            benchmark_id=benchmark_id,
            merged_commit=merged_commit,
            patch_fingerprint=fp,
            baseline_scorecard=cand_sc,
            watch_file=watch_file,
        )
    return {
        "ok": True,
        "status": "enrolled",
        "benchmark_id": benchmark_id,
        "merged_commit": str(merged_commit),
        "patch_fingerprint": fp,
        "watch_record": watch_rec,
        "dry_run": bool(dry_run),
    }
