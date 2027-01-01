#!/usr/bin/env python3
"""Layer 1 RSI CLI: Automatic Friction-to-Eval Miner.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run computes the plan and mutates nothing on disk.
- Exit codes: 0 = clusters mined, 1 = no friction found, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.miner import (  # noqa: E402
    DEFAULT_BENCHMARKS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_LOG_PATH,
    export_mined_benchmarks,
    mine_friction_clusters,
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mine production friction into ranked RSI benchmarks (read-only).")
    p.add_argument("--log-path", type=Path, default=DEFAULT_LOG_PATH, help="Path to launcher.log")
    p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite settings.db (opened ?mode=ro)")
    p.add_argument("--no-log", action="store_true", help="Skip log mining")
    p.add_argument("--no-db", action="store_true", help="Skip DB workflow stall mining")
    p.add_argument("--out", type=Path, default=DEFAULT_BENCHMARKS_DIR, help="Output directory for benchmark JSONs")
    p.add_argument("--top", type=int, default=20, help="Maximum number of top-ranked clusters to emit")
    p.add_argument("--dry-run", action="store_true", help="Compute ranked clusters without writing files")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    log_path = None if args.no_log else args.log_path
    db_path = None if args.no_db else args.db_path

    try:
        clusters = mine_friction_clusters(log_path=log_path, db_path=db_path)
        if args.top > 0:
            clusters = clusters[: args.top]
        planned = export_mined_benchmarks(clusters, out_dir=args.out, dry_run=args.dry_run)
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "log_path": str(log_path) if log_path else None,
        "db_path": str(db_path) if db_path else None,
        "out_dir": str(args.out),
        "clusters_count": len(clusters),
        "written_files": [] if args.dry_run else planned,
        "planned_files": planned if args.dry_run else [],
        "clusters": clusters,
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Mined {len(clusters)} RSI friction cluster(s) (dry_run={args.dry_run})")
        for idx, c in enumerate(clusters, start=1):
            print(
                f"  #{idx} [{c['failure_class']}] {c['tool_or_module']} "
                f"calls={c['observed_calls']} sec={c['observed_seconds']} impact={c['impact_score']}"
            )

    return 0 if clusters else 1


if __name__ == "__main__":
    raise SystemExit(main())
