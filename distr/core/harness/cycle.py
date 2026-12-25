"""Closed-loop self-improvement cycle: failures -> corpus -> local model -> factory -> recursion
-> library -> re-judge -> ops gate.

Adoption gate (hard): skills eval failures must not increase, behaviour eval results must not
regress (all pass + gating pass), DHB must stay reproducible and not fall, recursion sweep must not
regress (fleet auto-revert must be 0). On rejection, any factory changes are rolled back from the
pre-cycle snapshot and the reject reason is recorded honestly. Cycle history is append-only under
`.decisions/harness/cycles/` (never secrets). Kill switch: DECISIONS_HARNESS_CYCLE=0.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.evals.behaviour import run_behaviour_suite

ROOT = Path(__file__).resolve().parents[3]


def cycle_enabled() -> bool:
    import os

    return str(os.environ.get("DECISIONS_HARNESS_CYCLE") or "").strip() != "0"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _skills_metrics(report: dict[str, Any]) -> dict[str, Any]:
    totals = report.get("totals") or {}
    failures = report.get("failures") or []
    return {
        "positive_passed": totals.get("positive_passed"),
        "positive_total": totals.get("positive_total"),
        "negative_passed": totals.get("negative_passed"),
        "negative_total": totals.get("negative_total"),
        "failures": len(failures),
        "failure_cases": failures[:20],
        "fire_accuracy": totals.get("fire_accuracy"),
        "false_fire_pass_rate": totals.get("false_fire_pass_rate"),
    }


def _behaviour_metrics(report: dict[str, Any]) -> dict[str, Any]:
    totals = report.get("totals") or {}
    return {
        "passed": totals.get("passed"),
        "executed": totals.get("executed"),
        "failed": totals.get("failed"),
        "gating_passed": totals.get("gating_passed"),
        "gating_total": totals.get("gating_total"),
        "pending": totals.get("pending"),
        "ok": bool(report.get("passed")) and totals.get("gating_passed") == totals.get("gating_total"),
    }


def _dhb_metrics() -> dict[str, Any]:
    try:
        from distr.core.evals.dhb import latest_report

        report = latest_report() or {}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": str(exc)[:160]}
    if not report:
        return {"available": False}
    rows = report.get("rows") or []
    full = next((r for r in rows if r.get("harness") == "decisionsai"
                 and r.get("model") == "local-router"), None)
    vanilla = next((r for r in rows if r.get("harness") == "vanilla-baseline"), None)
    return {
        "available": True,
        "ok": report.get("ok"),
        "reproducible": (report.get("reproducibility") or {}).get("reproducible"),
        "full_overall": (full or {}).get("overall"),
        "vanilla_overall": (vanilla or {}).get("overall"),
        "external_rows": report.get("external_rows", 0),
    }


def _normalise_behaviour_from_nightly(nightly: dict[str, Any]) -> dict[str, Any] | None:
    behaviour = nightly.get("behaviour")
    if not isinstance(behaviour, dict):
        return None
    totals = behaviour.get("totals") or {}
    return {"totals": totals, "passed": bool(nightly.get("thresholds", {}).get("behaviour_passed"))}


def _normalise_skills_from_nightly(nightly: dict[str, Any]) -> dict[str, Any] | None:
    skills = nightly.get("skills_eval")
    if not isinstance(skills, dict):
        return None
    return {"totals": skills.get("totals") or {}, "failures": skills.get("failures") or []}


def run_cycle(root: str | Path | None = None, *, failure_cases: list[dict[str, Any]] | None = None,
              nightly_report: dict[str, Any] | None = None,
              write_history: bool = True) -> dict[str, Any]:
    base = Path(root or ROOT).expanduser().resolve()
    cycle_id = f"{date.today().isoformat()}-{uuid.uuid4().hex[:8]}"
    if not cycle_enabled():
        return {"suite": "harness_cycle", "cycle_id": cycle_id, "ok": True, "skipped": True,
                "reason": "cycle_disabled"}
    registry_path = base / "skills" / "skills_registry.json"
    if not registry_path.is_file():
        return {"suite": "harness_cycle", "cycle_id": cycle_id, "ok": True, "skipped": True,
                "reason": "workspace_without_skills", "root": str(base)}

    from distr.core.judgment.corpus import corpus_stats, harvest_judgments
    from distr.core.skills import evals as skills_evals
    from distr.core.workflow import skill_factory
    from distr.core.workflow.skill_factory import run_factory, skill_workspace

    steps: dict[str, Any] = {}
    # ---- before metrics
    nightly_skills = _normalise_skills_from_nightly(nightly_report or {})
    nightly_behaviour = _normalise_behaviour_from_nightly(nightly_report or {})
    if nightly_skills is not None:
        before_skills_report = nightly_skills
    else:
        with skill_workspace(base, dry_run=True):
            before_skills_report = skills_evals.run_suite(evals_dir=base / "skills" / "evals")
    before_skills = _skills_metrics(before_skills_report)
    if nightly_behaviour is not None:
        before_behaviour_report = nightly_behaviour
    else:
        before_behaviour_report = run_behaviour_suite()
    before_behaviour = _behaviour_metrics(before_behaviour_report)
    before_dhb = _dhb_metrics()

    # ---- judgment corpus + local model
    try:
        harvested = harvest_judgments()
        stats = corpus_stats()
        trained = False
        if int(stats.get("records") or 0) >= 5:
            from distr.core.judgment.serve import train_and_save

            train_and_save()
            trained = True
        steps["corpus"] = {"harvest": harvested, "records": stats.get("records"),
                           "local_model_trained": trained}
    except Exception as exc:  # noqa: BLE001
        steps["corpus"] = {"error": str(exc)[:200]}

    # ---- skill factory (seeded failures or real suite failures)
    cases = list(failure_cases or [])
    if not cases:
        for failure in before_skills_report.get("failures") or []:
            if not isinstance(failure, dict):
                continue
            cases.append({
                "id": f"cycle:{failure.get('skill')}:{failure.get('kind')}",
                "source": "skill_eval",
                "kind": str(failure.get("kind") or "positive"),
                "skill": failure.get("skill"), "prompt": failure.get("prompt") or "",
                "top": failure.get("top") or [], "detail": failure.get("detail") or "",
            })
    snapshot_dir: Path | None = None
    promoted = 0
    factory_report: dict[str, Any] = {"promoted": 0, "discarded": 0, "changes": [],
                                      "skipped": "no_failures"}
    if cases:
        snapshot_dir = Path(tempfile.mkdtemp(prefix="cycle-snap-")) / "skills"
        shutil.copytree(base / "skills", snapshot_dir)
        try:
            factory_report = run_factory(root=base, failure_cases=cases,
                                         author_session="cycle-author", gate_session="cycle-gate")
        except Exception as exc:  # noqa: BLE001
            factory_report = {"promoted": 0, "discarded": 0, "changes": [], "error": str(exc)[:200]}
        promoted = int(factory_report.get("promoted") or 0)
    steps["factory"] = {
        "cases": len(cases), "promoted": promoted,
        "discarded": int(factory_report.get("discarded") or 0),
        "changes": [{k: ch.get(k) for k in ("change_id", "mode", "target_skill", "change_type",
                                            "status", "reason", "proof_ok")}
                    for ch in (factory_report.get("changes") or [])],
    }

    # ---- after metrics (only re-run when something changed)
    if promoted:
        with skill_workspace(base, dry_run=True):
            after_skills_report = skills_evals.run_suite(evals_dir=base / "skills" / "evals")
        after_behaviour_report = run_behaviour_suite()
    else:
        after_skills_report = before_skills_report
        after_behaviour_report = before_behaviour_report
    after_skills = _skills_metrics(after_skills_report)
    after_behaviour = _behaviour_metrics(after_behaviour_report)
    after_dhb = _dhb_metrics()

    # ---- recursion sweep + library
    cycles_dir = base / ".decisions" / "harness" / "cycles"
    sweep_root = cycles_dir / cycle_id / "sweep"
    recursion_metrics: dict[str, Any]
    try:
        from distr.core.harness.schedule import run_sweep

        sweep = run_sweep(domains=["code-review", "code-graph", "proof", "design"],
                          mode="parallel", k=1, workers=4, seed=42, root=sweep_root)
        recursion_metrics = {
            "ok": sweep.get("ok"), "scheduler": sweep.get("scheduler"),
            "tasks": len(sweep.get("rows") or []),
            "score_gains": sum(1 for r in sweep.get("rows") or []
                               if float(r.get("score_after") or 0) > float(r.get("score_before") or 0)),
            "regressions": sum(1 for r in sweep.get("rows") or []
                               if float(r.get("score_after") or 0) < float(r.get("score_before") or 0)),
            "auto_reverted": int((sweep.get("fleet") or {}).get("auto_reverted") or 0),
            "ledger_totals": sweep.get("ledger_totals"),
            "library_domains": sorted((sweep.get("library_domains") or {}).keys()),
            "library_entries": {k: len(v) for k, v in (sweep.get("library_domains") or {}).items()},
        }
    except Exception as exc:  # noqa: BLE001
        recursion_metrics = {"ok": False, "error": str(exc)[:200], "regressions": 1}
    steps["recursion"] = recursion_metrics

    # ---- adoption gate
    skills_ok = after_skills["failures"] <= before_skills["failures"]
    behaviour_ok = bool(after_behaviour.get("ok")) and \
        (after_behaviour.get("passed") or 0) >= (before_behaviour.get("passed") or 0)
    dhb_ok = True
    if after_dhb.get("available") and before_dhb.get("available"):
        dhb_ok = bool(after_dhb.get("reproducible")) and \
            float(after_dhb.get("full_overall") or 0) >= float(before_dhb.get("full_overall") or 0)
    elif after_dhb.get("available"):
        dhb_ok = bool(after_dhb.get("reproducible"))
    recursion_ok = (int(recursion_metrics.get("regressions") or 0) == 0
                    and int(recursion_metrics.get("auto_reverted") or 0) == 0)
    accepted = bool(skills_ok and behaviour_ok and dhb_ok and recursion_ok)
    rolled_back = False
    rollback_reason = ""
    if not accepted and promoted and snapshot_dir is not None:
        shutil.rmtree(base / "skills", ignore_errors=True)
        shutil.copytree(snapshot_dir, base / "skills")
        rolled_back = True
        rollback_reason = "; ".join(
            r for r in [("skills_regressed" if not skills_ok else ""),
                        ("behaviour_regressed" if not behaviour_ok else ""),
                        ("dhb_regressed" if not dhb_ok else ""),
                        ("recursion_regressed" if not recursion_ok else "")] if r)
    if snapshot_dir is not None:
        shutil.rmtree(snapshot_dir.parent, ignore_errors=True)

    metrics_before = {"skills": {k: v for k, v in before_skills.items() if k != "failure_cases"},
                      "behaviour": before_behaviour, "dhb": before_dhb}
    metrics_after = {"skills": {k: v for k, v in after_skills.items() if k != "failure_cases"},
                     "behaviour": after_behaviour, "dhb": after_dhb}
    payload: dict[str, Any] = {
        "suite": "harness_cycle",
        "cycle_id": cycle_id,
        "generated_at": _now(),
        "root": str(base),
        "ok": accepted,
        "accepted": accepted,
        "skipped": False,
        "promoted": 0 if rolled_back else promoted,
        "rolled_back": rolled_back,
        "rollback_reason": rollback_reason,
        "gates": {"skills_ok": skills_ok, "behaviour_ok": behaviour_ok,
                  "dhb_ok": dhb_ok, "recursion_ok": recursion_ok},
        "before": metrics_before,
        "after": metrics_after,
        "steps": steps,
        "cycle_history_dir": str(cycles_dir),
    }
    if write_history:
        try:
            cycles_dir.mkdir(parents=True, exist_ok=True)
            record_path = cycles_dir / f"{cycle_id}.json"
            record_path.write_text(json.dumps(payload, indent=2, default=str) + "\n",
                                   encoding="utf-8")
            with (cycles_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "cycle_id": cycle_id, "created_at": payload["generated_at"],
                    "accepted": accepted, "promoted": payload["promoted"],
                    "rolled_back": rolled_back, "reason": rollback_reason,
                }, sort_keys=True) + "\n")
            payload["record_path"] = str(record_path)
        except Exception as exc:  # noqa: BLE001
            payload["record_error"] = str(exc)[:160]
    return payload
