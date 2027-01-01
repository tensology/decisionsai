#!/usr/bin/env python3
"""Layer 2 RSI CLI: Unified RSI Fitness Scorecard.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run computes the scorecard and mutates nothing on disk.
- Exit codes: 0 = fitness_ok, 1 = regression/failure, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.miner import DEFAULT_BENCHMARKS_DIR, DEFAULT_LOG_PATH, mine_friction_clusters  # noqa: E402
from distr.core.rsi.scorecard import (  # noqa: E402
    DEFAULT_SCORECARDS_DIR,
    DEFAULT_SUITES,
    compute_scorecard,
    save_scorecard,
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Compute unified RSI fitness scorecard.")
    p.add_argument("--repo-root", type=Path, default=ROOT, help="Repository or worktree root")
    p.add_argument("--benchmarks-dir", type=Path, default=DEFAULT_BENCHMARKS_DIR, help="Mined benchmarks dir")
    p.add_argument("--mine-live", action="store_true", help="Mine launcher.log live if benchmarks-dir is empty")
    p.add_argument("--log-path", type=Path, default=DEFAULT_LOG_PATH, help="Log path for --mine-live")
    p.add_argument("--suites", nargs="*", default=list(DEFAULT_SUITES), help="Pytest suite paths to run")
    p.add_argument("--skip-tests", action="store_true", help="Skip pytest suites (ratchet + benchmarks only)")
    p.add_argument("--out", type=Path, default=DEFAULT_SCORECARDS_DIR, help="Scorecard output directory")
    p.add_argument("--label", default="scorecard", help="Filename prefix label")
    p.add_argument("--dry-run", action="store_true", help="Compute without writing scorecard JSON")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        benchmarks = None
        if args.mine_live:
            benchmarks = mine_friction_clusters(log_path=args.log_path, db_path=None)
        sc = compute_scorecard(
            repo_root=args.repo_root,
            benchmarks=benchmarks,
            benchmarks_dir=args.benchmarks_dir,
            suites=args.suites,
            skip_tests=args.skip_tests,
        )
        target_file = save_scorecard(sc, out_dir=args.out, label=args.label, dry_run=args.dry_run)
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "written_file": None if args.dry_run else target_file,
        "planned_file": target_file if args.dry_run else None,
        "scorecard": sc,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"RSI Scorecard ({sc['git_commit']}): fitness_ok={sc['fitness_ok']} "
            f"pass_rate={sc['pass_rate']} ratchet_ok={sc['ratchet_ok']} "
            f"median_calls={sc['median_tool_calls']} median_lat_ms={sc['median_latency_ms']}"
        )
    return 0 if sc["fitness_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
