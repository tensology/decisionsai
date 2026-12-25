"""Closed feedback loop: judgment corpus -> local model -> skill factory -> DHB benchmark -> ops.

The flywheel is the self-improving layer of the harness: real routed-task outcomes and triage
records feed the local judgment model, eval failures feed the skill factory, and the DHB benchmark
plus continuous-ops status close the measurement loop. ``run_flywheel`` is deterministic, never
mutates the repo's skills/registry (factory runs as a dry-run census), and is safe to schedule.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]


def run_flywheel(*, root: str | Path | None = None, json_out: str | Path | None = None) -> dict[str, Any]:
    base = Path(root or ROOT).expanduser().resolve()
    steps: dict[str, Any] = {}

    # 1. Judgment corpus: harvest new gold/triage records and retrain the local router model.
    try:
        from distr.core.judgment.corpus import corpus_stats, harvest_judgments
        from distr.core.judgment.serve import train_and_save

        harvest = harvest_judgments()
        stats = corpus_stats()
        steps["corpus"] = {"harvest": harvest, "stats": stats}
        train: dict[str, Any]
        if int(stats.get("records") or 0) >= 5:
            try:
                train = {"ok": True, **train_and_save()}
            except Exception as exc:  # noqa: BLE001
                train = {"ok": False, "error": str(exc)}
        else:
            train = {"ok": False, "skipped": "corpus_below_minimum"}
        steps["local_model"] = train
    except Exception as exc:  # noqa: BLE001
        steps["corpus"] = {"error": str(exc)}
        steps["local_model"] = {"ok": False, "error": str(exc)}

    # 2. Skill factory census (dry-run: never mutates the repo's skills/registry).
    try:
        from distr.core.workflow.skill_factory import factory_metrics, run_factory

        dry = run_factory(root=base, dry_run=True)
        steps["factory"] = {
            "dry_run": True,
            "cases": dry.get("cases", 0),
            "clusters": len(dry.get("clusters") or []),
            "proposals": len(dry.get("proposals") or []),
            "metrics": factory_metrics(),
        }
    except Exception as exc:  # noqa: BLE001
        steps["factory"] = {"error": str(exc)}

    # 3. DHB benchmark state (built-in + external rows) and ops dashboard.
    try:
        from distr.core.evals.dhb import latest_report

        report = latest_report() or {}
        rows = report.get("rows") or []
        full = next((r for r in rows if r.get("harness") == "decisionsai"
                     and r.get("model") == "local-router"), None)
        vanilla = next((r for r in rows if r.get("harness") == "vanilla-baseline"), None)
        steps["dhb"] = {
            "available": bool(report),
            "ok": report.get("ok"),
            "reproducible": (report.get("reproducibility") or {}).get("reproducible"),
            "rows": len(rows),
            "external_rows": report.get("external_rows", 0),
            "full_overall": (full or {}).get("overall"),
            "vanilla_overall": (vanilla or {}).get("overall"),
        }
    except Exception as exc:  # noqa: BLE001
        steps["dhb"] = {"available": False, "error": str(exc)}

    try:
        from distr.core.ops.continuous import ops_status

        status = ops_status(base)
        steps["ops"] = {"cards_open": (status.get("cards") or {}).get("open"),
                        "judgment": status.get("judgment"),
                        "packs": status.get("packs"),
                        "dhb": status.get("dhb")}
    except Exception as exc:  # noqa: BLE001
        steps["ops"] = {"error": str(exc)}

    corpus_records = int(((steps.get("corpus") or {}).get("stats") or {}).get("records") or 0)
    trained = bool((steps.get("local_model") or {}).get("ok"))
    dhb_ok = bool((steps.get("dhb") or {}).get("ok"))
    reproducible = bool((steps.get("dhb") or {}).get("reproducible"))
    factory_ok = "error" not in (steps.get("factory") or {})
    ok = bool(corpus_records >= 5 and trained and factory_ok and dhb_ok and reproducible)
    payload = {
        "suite": "flywheel",
        "generated_at": date.today().isoformat(),
        "root": str(base),
        "ok": ok,
        "loop": ["harvest_judgments", "train_local_model", "factory_dry_run_census",
                 "dhb_benchmark", "ops_status"],
        "steps": steps,
    }
    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
        payload["evidence"] = str(out)
    return payload


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    parser.add_argument("--json-out", default="")
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    payload = run_flywheel(root=args.root, json_out=(args.json_out or None))
    if args.as_json:
        print(json.dumps(payload, default=str))
    else:
        steps = payload["steps"]
        print(f"Harness flywheel: {'PASS' if payload['ok'] else 'FAIL'}")
        print(f"  corpus: {((steps.get('corpus') or {}).get('stats') or {})} | loaded: "
              f"{(steps.get('corpus') or {}).get('harvest')}")
        print(f"  local model: {(steps.get('local_model') or {}).get('ok')} | factory dry-run: "
              f"{(steps.get('factory') or {}).get('proposals', 0)} proposals | dhb: "
              f"{(steps.get('dhb') or {}).get('full_overall')} vs vanilla {(steps.get('dhb') or {}).get('vanilla_overall')}")
        if payload.get("evidence"):
            print(f"  evidence: {payload['evidence']}")
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
