"""Phase 3 S3 RSI: Scheduled Nightly + Watchdog Runner Integration.

Serializes scheduled RSI passes via non-blocking OS flock (never unlinking the
lock file on exit), enforces the 06:00 local nightly window when scheduled=True,
and persists active 7-day post-merge drift watch records in merged_watch.jsonl.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
from typing import Any

from distr.core.rsi.loop import run_rsi_loop
from distr.core.rsi.miner import DEFAULT_RSI_DIR
from distr.core.rsi.scorecard import REPO_ROOT, compute_scorecard

DEFAULT_WATCH_FILE = DEFAULT_RSI_DIR / "merged_watch.jsonl"
DEFAULT_LOCK_FILE = DEFAULT_RSI_DIR / "scheduler.lock"


def is_within_nightly_window(
    now: datetime | None = None,
    *,
    start_hour: int = 6,
    window_minutes: int = 30,
) -> bool:
    """Return True when `now` falls within the 06:00..06:29 scheduled window."""
    dt = now or datetime.now().astimezone()
    return dt.hour == int(start_hour) and 0 <= dt.minute < int(window_minutes)


def enroll_merged_commit(
    *,
    benchmark_id: str,
    merged_commit: str,
    baseline_scorecard: dict[str, Any],
    patch_fingerprint: str = "",
    window_days: int = 7,
    enrolled_at_utc: str | None = None,
    watch_file: Path | str = DEFAULT_WATCH_FILE,
) -> dict[str, Any]:
    """Enroll an approved & merged RSI commit for 7-day post-merge drift checks."""
    record = {
        "enrolled_at_utc": enrolled_at_utc or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": str(benchmark_id),
        "merged_commit": str(merged_commit),
        "patch_fingerprint": str(patch_fingerprint or merged_commit),
        "baseline_scorecard": dict(baseline_scorecard or {}),
        "window_days": int(window_days),
        "status": "watching",
    }
    p = Path(watch_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def load_active_watch_records(
    watch_file: Path | str = DEFAULT_WATCH_FILE,
    *,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return all watching records still within their post-merge drift window."""
    p = Path(watch_file)
    if not p.is_file():
        return []
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    active: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict) or rec.get("status") != "watching":
            continue
        raw_ts = str(rec.get("enrolled_at_utc") or "").strip()
        try:
            enrolled = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if enrolled.tzinfo is None:
                enrolled = enrolled.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        window = int(rec.get("window_days") or 7)
        if now - enrolled <= timedelta(days=window):
            active.append(rec)
    return active


def run_scheduled_rsi_pass(
    *,
    scheduled: bool = True,
    force: bool = False,
    now: datetime | None = None,
    repo_root: Path | str = REPO_ROOT,
    watch_file: Path | str = DEFAULT_WATCH_FILE,
    lock_file: Path | str = DEFAULT_LOCK_FILE,
    current_scorecard_override: dict[str, Any] | None = None,
    dry_run: bool = False,
    **loop_kwargs: Any,
) -> dict[str, Any]:
    """Run one serialized RSI loop + 7-day drift watch pass."""
    if scheduled and not force and not is_within_nightly_window(now):
        return {
            "schema": "decisionsai-rsi-scheduled-v1",
            "scheduled": True,
            "ran": False,
            "skipped": "outside_nightly_window",
            "loop": None,
        }

    lp = Path(lock_file)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = lp.open("a+")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {
                "schema": "decisionsai-rsi-scheduled-v1",
                "scheduled": bool(scheduled),
                "ran": False,
                "skipped": "already_running",
                "loop": None,
            }

        now_utc = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        active_watches = load_active_watch_records(watch_file, now_utc=now_utc)
        drift_records: list[dict[str, Any]] = []
        if active_watches:
            curr_sc = current_scorecard_override or compute_scorecard(
                repo_root=repo_root,
                skip_tests=bool(loop_kwargs.get("skip_tests", False)),
                replay_benchmarks=bool(loop_kwargs.get("replay_benchmarks", True)),
            )
            for rec in active_watches:
                drift_records.append(dict(rec, current_scorecard=curr_sc))

        loop_summary = run_rsi_loop(
            repo_root=repo_root,
            drift_records=drift_records,
            dry_run=dry_run,
            **loop_kwargs,
        )
        return {
            "schema": "decisionsai-rsi-scheduled-v1",
            "scheduled": bool(scheduled),
            "ran": True,
            "skipped": None,
            "active_watches": len(active_watches),
            "loop": loop_summary,
        }
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()
