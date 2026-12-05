#!/usr/bin/env python3
"""CLI for the DecisionsAI Battlefield Evaluation & History Harvester framework.

Examples:
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py run
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py run --live
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py harvest --days 7
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.evals import (
    format_scorecard,
    harvest_conversation_mistakes,
    run_deterministic_suite,
    run_live_llm_suite,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DecisionsAI Battlefield Eval & History Harvester")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the battlefield evaluation suite")
    run_p.add_argument("--live", action="store_true", help="Run against the real configured LLM using safe mocked tools")
    run_p.add_argument("--model", default="", help="Optional model override for --live mode")
    run_p.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON report")

    harv_p = sub.add_parser("harvest", help="Harvest recent conversation failures from settings.db")
    harv_p.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    harv_p.add_argument("--limit", type=int, default=30, help="Max cases to harvest")
    harv_p.add_argument("--db", default="", help="Optional path to settings.db")
    harv_p.add_argument("--all-chats", action="store_true", help="Include automation/system threads too")
    harv_p.add_argument("--out", default="", help="Write anonymized JSON cases to this file")

    args = parser.parse_args(argv)

    if args.command == "run":
        report = run_live_llm_suite(model_override=args.model) if args.live else run_deterministic_suite()
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_scorecard(report))
        return 0 if report.failed_count == 0 else 1

    if args.command == "harvest":
        cases = harvest_conversation_mistakes(
            db_path=args.db or None,
            days=args.days,
            limit=args.limit,
            only_human_chats=not args.all_chats,
        )
        payload = [c.to_dict() for c in cases]
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            print(f"Harvested {len(payload)} anonymized case(s) to {out_path}")
        else:
            print(f"Harvested {len(payload)} anonymized failure case(s) from last {args.days} day(s):")
            for item in payload[:15]:
                print(
                    f"  - {item['case_id']} [{', '.join(item['categories'])}] "
                    f"in={item['user_input'][:65]!r} out={item['assistant_response'][:65]!r}"
                )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
