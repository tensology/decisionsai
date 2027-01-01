"""Layer 5 RSI: Pre-Verified Evidence Packet & 7-Day Drift Watchdog.

Packages gate-approved RSI candidates into concise human-approval evidence packets
(never auto-merging), runs 7-day post-merge drift checks against baseline scorecards,
records negative knowledge (local JSONL + optional MemPalace drawer callback) so the
loop never oscillates, and generates human-gated revert proposals on drift.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from distr.core.mempalace.selfimprove.redact import redact
from distr.core.rsi.miner import DEFAULT_RSI_DIR

DEFAULT_PACKETS_DIR = DEFAULT_RSI_DIR / "packets"
DEFAULT_NEGATIVE_MEMORY_PATH = DEFAULT_RSI_DIR / "negative_memory.jsonl"
DEFAULT_DRIFT_WINDOW_DAYS = 7
DEFAULT_DRIFT_THRESHOLD_PCT = 15.0
MEMPALACE_WING = "decisionsai"
MEMPALACE_NEGATIVE_ROOM = "rsi-negative-memory"
MEMPALACE_ADDED_BY = "mac:codex:decisionsai"


def fingerprint_diff(diff_text: str) -> str:
    return hashlib.sha256((diff_text or "").encode("utf-8")).hexdigest()[:16]


def _render_packet_markdown(packet: dict[str, Any]) -> str:
    ba = packet["before_after"]
    lines = [
        f"# RSI Approval Packet: `{packet['benchmark_id']}`",
        "",
        f"- **Approval required:** `{packet['approval_required']}` (`auto_merge={packet['auto_merge']}`)",
        f"- **Gate decision:** `{packet['decision']}`",
        f"- **Changed files:** {', '.join(f'`{p}`' for p in packet['changed_files']) or 'none'}",
        f"- **Call reduction:** `{packet['call_reduction_pct']}%` | **Latency reduction:** `{packet['latency_reduction_pct']}%`",
        "",
        "## Before vs After Fitness",
        "| Metric | Baseline | Candidate |",
        "|---|---:|---:|",
        f"| Pass rate | {ba['baseline'].get('pass_rate')} | {ba['candidate'].get('pass_rate')} |",
        f"| Median tool calls | {ba['baseline'].get('median_tool_calls')} | {ba['candidate'].get('median_tool_calls')} |",
        f"| Median latency (ms) | {ba['baseline'].get('median_latency_ms')} | {ba['candidate'].get('median_latency_ms')} |",
        f"| Ratchet OK | {ba['baseline'].get('ratchet_ok')} | {ba['candidate'].get('ratchet_ok')} |",
        "",
        "## Unified Diff (Redacted)",
        "```diff",
        packet["diff"].rstrip(),
        "```",
        "",
    ]
    return "\n".join(lines)


def build_approval_packet(
    proposal: dict[str, Any],
    verdict: dict[str, Any],
    *,
    out_dir: Path | str = DEFAULT_PACKETS_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Package a Layer 4-approved proposal into a redacted approval packet."""
    bench_id = str(proposal.get("benchmark_id") or verdict.get("benchmark_id") or "unknown")
    if not verdict.get("approved"):
        return {
            "schema": "decisionsai-rsi-packet-v1",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "benchmark_id": bench_id,
            "ready_for_approval": False,
            "approval_required": True,
            "auto_merge": False,
            "decision": str(verdict.get("decision") or "discard"),
            "reasons": list(verdict.get("reasons") or ["verdict_not_approved"]),
        }

    redacted_diff = redact(str(proposal.get("diff") or ""))
    packet: dict[str, Any] = {
        "schema": "decisionsai-rsi-packet-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": bench_id,
        "patch_fingerprint": fingerprint_diff(redacted_diff),
        "ready_for_approval": True,
        "approval_required": True,
        "auto_merge": False,
        "decision": "approve",
        "changed_files": list(proposal.get("changed_files") or []),
        "call_reduction_pct": float(verdict.get("call_reduction_pct") or 0.0),
        "latency_reduction_pct": float(verdict.get("latency_reduction_pct") or 0.0),
        "before_after": {
            "baseline": dict(proposal.get("baseline_scorecard") or {}),
            "candidate": dict(proposal.get("candidate_scorecard") or {}),
        },
        "paired_report": verdict.get("paired_report"),
        "diff": redacted_diff,
    }

    if not dry_run:
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", bench_id).strip("_") or "packet"
        json_path = target / f"packet_{slug}.json"
        md_path = target / f"packet_{slug}.md"
        json_path.write_text(json.dumps(packet, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        md_path.write_text(_render_packet_markdown(packet), encoding="utf-8")
        packet["packet_json_path"] = str(json_path)
        packet["packet_md_path"] = str(md_path)

    return packet


def is_known_negative_pattern(
    benchmark_id: str,
    patch_fingerprint: str,
    *,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
) -> bool:
    """Return True if (benchmark_id, patch_fingerprint) already caused post-merge drift."""
    p = Path(negative_memory_path)
    if not p.is_file():
        return False
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("benchmark_id") == benchmark_id and rec.get("patch_fingerprint") == patch_fingerprint:
            return True
    return False


def check_post_merge_drift(
    *,
    benchmark_id: str,
    merged_commit: str,
    baseline_scorecard: dict[str, Any],
    current_scorecard: dict[str, Any],
    patch_fingerprint: str = "",
    window_days: int = DEFAULT_DRIFT_WINDOW_DAYS,
    drift_threshold_pct: float = DEFAULT_DRIFT_THRESHOLD_PCT,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
    mempalace_writer: Callable[..., Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run a 7-day post-merge drift check; record negative memory & revert proposal on drift."""
    reasons: list[str] = []

    if not current_scorecard.get("ratchet_ok", False):
        reasons.append("ratchet_regressed")
    if float(current_scorecard.get("pass_rate", 0.0)) < float(baseline_scorecard.get("pass_rate", 0.0)):
        reasons.append("pass_rate_regressed")
    if not current_scorecard.get("fitness_ok", False):
        reasons.append("fitness_not_ok")

    b_calls = float(baseline_scorecard.get("median_tool_calls") or 0.0)
    c_calls = float(current_scorecard.get("median_tool_calls") or 0.0)
    if b_calls > 0:
        call_inc = ((c_calls - b_calls) / b_calls) * 100.0
        if call_inc >= drift_threshold_pct:
            reasons.append(f"tool_calls_drifted:+{call_inc:.1f}%")

    b_lat = float(baseline_scorecard.get("median_latency_ms") or 0.0)
    c_lat = float(current_scorecard.get("median_latency_ms") or 0.0)
    if b_lat > 0:
        lat_inc = ((c_lat - b_lat) / b_lat) * 100.0
        if lat_inc >= drift_threshold_pct:
            reasons.append(f"latency_drifted:+{lat_inc:.1f}%")

    drift_detected = len(reasons) > 0
    revert_proposal: dict[str, Any] | None = None
    negative_entry: dict[str, Any] | None = None

    if drift_detected:
        revert_proposal = {
            "action": "revert_proposal",
            "target_commit": merged_commit,
            "benchmark_id": benchmark_id,
            "reasons": reasons,
            "requires_human_approval": True,
            "auto_revert": False,
        }
        negative_entry = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "benchmark_id": benchmark_id,
            "merged_commit": merged_commit,
            "patch_fingerprint": patch_fingerprint or merged_commit,
            "window_days": int(window_days),
            "reasons": reasons,
            "summary": redact(
                f"RSI drift detected for {benchmark_id} (commit {merged_commit}): {', '.join(reasons)}"
            ),
        }
        if not dry_run:
            neg_path = Path(negative_memory_path)
            neg_path.parent.mkdir(parents=True, exist_ok=True)
            with neg_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(negative_entry, sort_keys=True) + "\n")
            if mempalace_writer is not None:
                mempalace_writer(
                    wing=MEMPALACE_WING,
                    room=MEMPALACE_NEGATIVE_ROOM,
                    content=negative_entry["summary"],
                    added_by=MEMPALACE_ADDED_BY,
                    metadata={
                        "benchmark_id": benchmark_id,
                        "merged_commit": merged_commit,
                        "patch_fingerprint": negative_entry["patch_fingerprint"],
                    },
                )

    return {
        "schema": "decisionsai-rsi-drift-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": benchmark_id,
        "merged_commit": merged_commit,
        "window_days": int(window_days),
        "drift_detected": drift_detected,
        "reasons": reasons,
        "revert_proposal": revert_proposal,
        "negative_memory_recorded": bool(drift_detected and not dry_run),
    }
