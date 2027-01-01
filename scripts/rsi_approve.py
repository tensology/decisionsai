#!/usr/bin/env python3
"""Phase 3 S4 RSI CLI: One-Line Approval Queue & Auto-Watchdog Enrollment.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run mutates nothing on disk.
- Exit codes: 0 = success, 1 = empty queue / not found, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.approval import (  # noqa: E402
    discard_packet,
    enroll_approved_packet,
    list_pending_packets,
    show_packet,
)
from distr.core.rsi.scheduler import DEFAULT_WATCH_FILE  # noqa: E402
from distr.core.rsi.watchdog import DEFAULT_NEGATIVE_MEMORY_PATH, DEFAULT_PACKETS_DIR  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Inspect, discard, or enroll merged RSI approval packets.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="List pending approval packets")
    mode.add_argument("--show", metavar="BENCHMARK_ID", help="Show 3-line summary for one packet")
    mode.add_argument("--discard", metavar="BENCHMARK_ID", help="Discard a packet and record negative memory")
    mode.add_argument("--enroll-merged", metavar="BENCHMARK_ID", help="Enroll a merged commit into 7-day drift watch")

    p.add_argument("--commit", default="HEAD", help="Merged git commit SHA (for --enroll-merged)")
    p.add_argument("--reason", default="human_discarded", help="Reason for --discard")
    p.add_argument("--packets-dir", type=Path, default=DEFAULT_PACKETS_DIR, help="Approval packets directory")
    p.add_argument("--watch-file", type=Path, default=DEFAULT_WATCH_FILE, help="Post-merge watch JSONL")
    p.add_argument("--negative-memory", type=Path, default=DEFAULT_NEGATIVE_MEMORY_PATH, help="Negative memory JSONL")
    p.add_argument("--dry-run", action="store_true", help="Simulate without mutating files")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.list:
            items = list_pending_packets(args.packets_dir)
            payload = {"ok": True, "count": len(items), "packets": items}
            if args.as_json:
                print(json.dumps(payload, indent=2))
            else:
                for it in items:
                    print(f"- {it['benchmark_id']} (call_red={it['call_reduction_pct']}%, lat_red={it['latency_reduction_pct']}%)")
            return 0 if items else 1

        if args.show:
            pkt = show_packet(args.show, packets_dir=args.packets_dir)
            if not pkt:
                if args.as_json:
                    print(json.dumps({"ok": False, "error": "not_found", "benchmark_id": args.show}))
                return 1
            if args.as_json:
                print(json.dumps({"ok": True, "packet": pkt}, indent=2))
            else:
                for line in pkt["summary_lines"]:
                    print(line)
            return 0

        if args.discard:
            res = discard_packet(
                args.discard,
                reason=args.reason,
                packets_dir=args.packets_dir,
                negative_memory_path=args.negative_memory,
                dry_run=args.dry_run,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Discard {args.discard}: {res['status']}")
            return 0 if res.get("ok") else 1

        res = enroll_approved_packet(
            args.enroll_merged,
            merged_commit=args.commit,
            packets_dir=args.packets_dir,
            watch_file=args.watch_file,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Enroll {args.enroll_merged}: {res['status']} (commit={args.commit})")
        return 0 if res.get("ok") else 1
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
