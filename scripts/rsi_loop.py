#!/usr/bin/env python3
"""Phase 2 R4 RSI CLI: Autonomous Closed-Loop Runner.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run runs without writing packets, negative memory, or MemPalace drawers.
- Exit codes: 0 = approval packet(s) ready, 1 = no packets ready or drift alert, 2 = error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.loop import DEFAULT_MAX_BENCHMARKS_PER_RUN, run_rsi_loop  # noqa: E402
from distr.core.rsi.miner import DEFAULT_DB_PATH, DEFAULT_LOG_PATH  # noqa: E402
from distr.core.rsi.scorecard import DEFAULT_SUITES  # noqa: E402
from distr.core.rsi.watchdog import DEFAULT_NEGATIVE_MEMORY_PATH, DEFAULT_PACKETS_DIR  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run one bounded closed-loop RSI pass (never mutates main).")
    p.add_argument("--repo-root", type=Path, default=ROOT, help="Repository root")
    p.add_argument("--log-path", type=Path, default=DEFAULT_LOG_PATH, help="Path to launcher.log")
    p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite DB (read-only)")
    p.add_argument("--no-log", action="store_true", help="Skip log mining")
    p.add_argument("--no-db", action="store_true", help="Skip DB mining")
    p.add_argument("--max-benchmarks", type=int, default=DEFAULT_MAX_BENCHMARKS_PER_RUN, help="Max benchmarks per run")
    p.add_argument("--suites", nargs="*", default=list(DEFAULT_SUITES), help="Pytest suites")
    p.add_argument("--skip-tests", action="store_true", help="Skip pytest suites")
    p.add_argument("--no-replay", action="store_true", help="Disable R1 replay harness")
    p.add_argument("--out", type=Path, default=DEFAULT_PACKETS_DIR, help="Approval packets output directory")
    p.add_argument("--negative-memory", type=Path, default=DEFAULT_NEGATIVE_MEMORY_PATH, help="Negative memory JSONL")
    p.add_argument("--dry-run", action="store_true", help="Run without writing artifacts")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        summary = run_rsi_loop(
            repo_root=args.repo_root,
            log_path=None if args.no_log else args.log_path,
            db_path=None if args.no_db else args.db_path,
            max_benchmarks=args.max_benchmarks,
            suites=args.suites,
            skip_tests=args.skip_tests,
            replay_benchmarks=not args.no_replay,
            packets_dir=args.out,
            negative_memory_path=args.negative_memory,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    payload = {"ok": True, "dry_run": bool(args.dry_run), "loop": summary}
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"RSI Loop: mined={summary['mined_count']} attempted={summary['attempted_count']} "
            f"packets_ready={summary['packets_ready']} drift_alerts={len(summary['drift_alerts'])}"
        )
    if summary["drift_alerts"]:
        return 1
    return 0 if summary["packets_ready"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
