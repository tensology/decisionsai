#!/usr/bin/env python3
"""CLI for the DecisionsAI Battlefield Evaluation & History Harvester framework.

Examples:
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py run
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py run --live
  ~/.virtualenvs/decisions/bin/python scripts/battlefield_eval.py gate --live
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
    run_trust_gate,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DecisionsAI Battlefield Eval & History Harvester")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the battlefield evaluation suite")
    run_p.add_argument("--live", action="store_true", help="Run against the real configured LLM using safe mocked tools")
    run_p.add_argument("--provider", default="", help="Optional provider override for --live (auto, openrouter, openai, ollama)")
    run_p.add_argument("--model", default="", help="Optional model override for --live mode")
    run_p.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON report")

    gate_p = sub.add_parser("gate", help="Run full pre-ship trust gate (tool hygiene + deterministic + optional live + optional pytest)")
    gate_p.add_argument("--live", action="store_true", help="Include live-LLM sandboxed Battlefield check")
    gate_p.add_argument("--provider", default="", help="Optional provider override for --live (auto, openrouter, openai, ollama)")
    gate_p.add_argument("--model", default="", help="Optional model override for --live mode")
    gate_p.add_argument("--pytest", dest="run_pytest", action="store_true", help="Also run core trust pytest suite")
    gate_p.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON summary")

    harv_p = sub.add_parser("harvest", help="Harvest recent conversation failures from settings.db")
    harv_p.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    harv_p.add_argument("--limit", type=int, default=30, help="Max cases to harvest")
    harv_p.add_argument("--db", default="", help="Optional path to settings.db")
    harv_p.add_argument("--all-chats", action="store_true", help="Include automation/system threads too")
    harv_p.add_argument("--out", default="", help="Write anonymized JSON cases to this file")

    args = parser.parse_args(argv)

    if args.command == "run":
        report = (
            run_live_llm_suite(model_override=args.model, provider_override=args.provider)
            if args.live
            else run_deterministic_suite()
        )
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_scorecard(report))
        return 0 if report.failed_count == 0 else 1

    if args.command == "gate":
        import subprocess

        outcome = run_trust_gate(
            include_live=args.live,
            model_override=args.model,
            provider_override=args.provider,
        )
        pytest_ok = True
        pytest_summary = "skipped"
        if args.run_pytest:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/evals/",
                    "tests/initiative/test_value_cards_api.py",
                    "tests/initiative/test_proactive_value_monitor.py",
                    "tests/initiative/test_initiative_phase3.py",
                    "tests/initiative/test_channel_select_20261112.py",
                    "-q",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            pytest_ok = proc.returncode == 0
            lines = [ln.strip() for ln in (proc.stdout or proc.stderr or "").splitlines() if ln.strip()]
            pytest_summary = lines[-1] if lines else ("passed" if pytest_ok else "failed")

        all_passed = bool(outcome["passed"]) and pytest_ok
        if args.as_json:
            clean = {k: v for k, v in outcome.items() if not k.startswith("_")}
            clean["passed"] = all_passed
            clean["pytest"] = {"ran": bool(args.run_pytest), "passed": pytest_ok, "summary": pytest_summary}
            print(json.dumps(clean, indent=2))
        else:
            reg = outcome["tool_registry"]
            det = outcome["_det_report"]
            live = outcome["_live_report"]
            print("DecisionsAI Pre-Ship Trust Gate")
            print(f"  [ {'PASS' if reg['passed'] else 'FAIL'} ] Tool Registry Hygiene ({reg['total_tools']} active tools, {len(reg['retired_workflow_tools'])} retired, {len(reg['empty_parameter_schemas'])} empty schemas)")
            print(f"  [ {'PASS' if det.failed_count == 0 else 'FAIL'} ] Deterministic Battlefield ({det.passed_count}/{det.total} passed)")
            if live is not None:
                print(f"  [ {'PASS' if live.failed_count == 0 else 'FAIL'} ] Live Battlefield ({live.model}: {live.passed_count}/{live.total} passed)")
            if args.run_pytest:
                print(f"  [ {'PASS' if pytest_ok else 'FAIL'} ] Core Trust Pytest ({pytest_summary})")
            print(f"Overall: {'PASS' if all_passed else 'FAIL'} ({outcome['duration_ms']:.0f}ms)")
            if det.failed_count:
                print("\n" + format_scorecard(det))
            if live is not None and live.failed_count:
                print("\n" + format_scorecard(live))
        return 0 if all_passed else 1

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
