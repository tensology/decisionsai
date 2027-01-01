#!/usr/bin/env python3
"""Layer 4 RSI CLI: Paired A/B Proof & Hard Safety Gate.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run evaluates the gate without writing verdict JSON to disk.
- Exit codes: 0 = approved, 1 = discarded, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.gate import (  # noqa: E402
    DEFAULT_MIN_REDUCTION_PCT,
    DEFAULT_VERDICTS_DIR,
    evaluate_rsi_gate,
    save_verdict,
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run Layer 4 RSI safety & paired A/B gate on a proposal.")
    p.add_argument("--proposal", type=Path, required=True, help="Path to Layer 3 proposal JSON")
    p.add_argument("--paired-rows", type=Path, default=None, help="Optional JSON file of paired holdout rows")
    p.add_argument("--min-reduction-pct", type=float, default=DEFAULT_MIN_REDUCTION_PCT, help="Min call/latency reduction %%")
    p.add_argument("--out", type=Path, default=DEFAULT_VERDICTS_DIR, help="Output directory for verdict JSON")
    p.add_argument("--dry-run", action="store_true", help="Evaluate without writing verdict JSON")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        proposal = json.loads(args.proposal.read_text(encoding="utf-8"))
        paired_rows = json.loads(args.paired_rows.read_text(encoding="utf-8")) if args.paired_rows else None
        verdict = evaluate_rsi_gate(
            proposal,
            paired_rows=paired_rows,
            min_reduction_pct=args.min_reduction_pct,
        )
        verdict_file = save_verdict(verdict, out_dir=args.out, dry_run=args.dry_run)
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "written_file": None if args.dry_run else verdict_file,
        "planned_file": verdict_file if args.dry_run else None,
        "verdict": verdict,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"RSI Gate ({verdict['benchmark_id']}): decision={verdict['decision']} "
            f"call_red={verdict['call_reduction_pct']}% lat_red={verdict['latency_reduction_pct']}%"
        )
    return 0 if verdict["approved"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
