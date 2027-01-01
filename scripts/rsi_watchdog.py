#!/usr/bin/env python3
"""Layer 5 RSI CLI: Pre-Verified Evidence Packet & 7-Day Drift Watchdog.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run computes without writing packets or negative memory to disk.
- Exit codes:
  - --packet: 0 = packet ready, 1 = verdict not approved, 2 = usage/error.
  - --drift:  0 = healthy (no drift), 1 = drift detected, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.watchdog import (  # noqa: E402
    DEFAULT_DRIFT_THRESHOLD_PCT,
    DEFAULT_DRIFT_WINDOW_DAYS,
    DEFAULT_NEGATIVE_MEMORY_PATH,
    DEFAULT_PACKETS_DIR,
    build_approval_packet,
    check_post_merge_drift,
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Build RSI approval packets or run 7-day post-merge drift watchdog.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--packet", action="store_true", help="Build approval evidence packet from proposal + verdict")
    mode.add_argument("--drift", action="store_true", help="Run post-merge drift check against baseline scorecard")

    p.add_argument("--proposal", type=Path, help="Layer 3 proposal JSON (--packet)")
    p.add_argument("--verdict", type=Path, help="Layer 4 verdict JSON (--packet)")
    p.add_argument("--out", type=Path, default=DEFAULT_PACKETS_DIR, help="Packet output directory")

    p.add_argument("--benchmark-id", default="rsi_benchmark", help="Benchmark ID (--drift)")
    p.add_argument("--merged-commit", default="HEAD", help="Merged commit SHA (--drift)")
    p.add_argument("--patch-fingerprint", default="", help="Optional patch fingerprint (--drift)")
    p.add_argument("--baseline-scorecard", type=Path, help="Baseline scorecard JSON (--drift)")
    p.add_argument("--current-scorecard", type=Path, help="Current scorecard JSON (--drift)")
    p.add_argument("--window-days", type=int, default=DEFAULT_DRIFT_WINDOW_DAYS, help="Drift window in days")
    p.add_argument("--drift-threshold-pct", type=float, default=DEFAULT_DRIFT_THRESHOLD_PCT, help="Drift threshold %%")
    p.add_argument("--negative-memory", type=Path, default=DEFAULT_NEGATIVE_MEMORY_PATH, help="Negative memory JSONL path")

    p.add_argument("--dry-run", action="store_true", help="Compute without writing to disk")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.packet:
            if not args.proposal or not args.verdict:
                raise ValueError("--packet requires --proposal and --verdict")
            proposal = json.loads(args.proposal.read_text(encoding="utf-8"))
            verdict = json.loads(args.verdict.read_text(encoding="utf-8"))
            pkt = build_approval_packet(proposal, verdict, out_dir=args.out, dry_run=args.dry_run)
            payload = {"ok": True, "dry_run": bool(args.dry_run), "packet": pkt}
            if args.as_json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"RSI Packet ({pkt['benchmark_id']}): ready={pkt['ready_for_approval']}")
            return 0 if pkt["ready_for_approval"] else 1

        if not args.baseline_scorecard or not args.current_scorecard:
            raise ValueError("--drift requires --baseline-scorecard and --current-scorecard")
        base_sc = json.loads(args.baseline_scorecard.read_text(encoding="utf-8"))
        curr_sc = json.loads(args.current_scorecard.read_text(encoding="utf-8"))
        drift = check_post_merge_drift(
            benchmark_id=args.benchmark_id,
            merged_commit=args.merged_commit,
            patch_fingerprint=args.patch_fingerprint,
            baseline_scorecard=base_sc,
            current_scorecard=curr_sc,
            window_days=args.window_days,
            drift_threshold_pct=args.drift_threshold_pct,
            negative_memory_path=args.negative_memory,
            dry_run=args.dry_run,
        )
        payload = {"ok": True, "dry_run": bool(args.dry_run), "drift": drift}
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"RSI Drift ({drift['benchmark_id']}): drift_detected={drift['drift_detected']} reasons={drift['reasons']}")
        return 1 if drift["drift_detected"] else 0
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
