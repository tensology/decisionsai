"""Skill trigger/routing evals for the DecisionsAI catalog.

Each eval case mirrors the addyosmani/agent-skills schema so cases can be imported
or written by hand:

    {
      "skill_name": "<skill id>",
      "trigger": {
        "positive": [{"prompt": "...", "top_k": 3}],
        "negative": [{"prompt": "...", "owner": "<skill that should fire instead>"}]
      },
      "evals": [{"id": 1, "prompt": "...", "expected_output": "...",
                 "files": [...], "expectations": ["..."]}]
    }

Deterministic checks (this module):
  * positive — the named skill appears in the router's top_k for the prompt
  * negative — the named skill does not fire (or the owner skill outranks it)

Behavioural expectations in ``evals[]`` are recorded as pending; Phase 5's
behavioural eval harness executes them with a model in the loop.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from distr.core.skills.router import route_skills

SKILLS_DIR = Path(__file__).resolve().parents[3] / "skills"
EVALS_DIR = SKILLS_DIR / "evals"


@dataclass
class CheckResult:
    skill: str
    kind: str  # positive | negative | assertion
    prompt: str
    passed: bool
    detail: str = ""
    top: list[str] = field(default_factory=list)
    owner: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def load_cases(evals_dir: Path | None = None) -> list[dict[str, Any]]:
    base = Path(evals_dir or EVALS_DIR)
    if not base.is_dir():
        return []
    cases: list[dict[str, Any]] = []
    for path in sorted(base.glob("*.json"), key=lambda p: p.name.lower()):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(payload, dict):
            payload.setdefault("_file", path.name)
            cases.append(payload)
    return cases


def known_skill_ids() -> set[str]:
    from distr.core.skills.catalog import registry_by_id

    return set(registry_by_id().keys())


def evaluate_case(case: dict[str, Any], *, known: set[str] | None = None, router_limit: int = 8) -> list[CheckResult]:
    known = known if known is not None else known_skill_ids()
    results: list[CheckResult] = []

    # --- assertion-style global cases (router.json)
    if "assertions" in case:
        for item in _as_list(case.get("assertions")):
            if not isinstance(item, dict):
                continue
            prompt = str(item.get("prompt") or "")
            top_k = int(item.get("top_k") or 3)
            expect_any = [str(s) for s in _as_list(item.get("expect_in_top"))]
            hits = route_skills(prompt, limit=max(top_k, router_limit))
            top = [h.id for h in hits]
            if expect_any:
                ok = any(skill in top[:top_k] for skill in expect_any)
                detail = f"expected any of {expect_any} in top {top_k}"
            else:
                forbid = [str(s) for s in _as_list(item.get("expect_not_in_top"))]
                ok = not any(skill in top[:top_k] for skill in forbid)
                detail = f"expected none of {forbid} in top {top_k}"
            results.append(
                CheckResult(skill="_router_", kind="assertion", prompt=prompt, passed=ok, detail=detail, top=top[:top_k])
            )
        return results

    skill_name = str(case.get("skill_name") or "").strip().lower()
    trigger = case.get("trigger") or {}
    if skill_name and skill_name not in known:
        results.append(
            CheckResult(skill=skill_name, kind="positive", prompt="", passed=False, detail="skill not in catalog")
        )
        return results

    for item in _as_list(trigger.get("positive")):
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("prompt") or "")
        top_k = int(item.get("top_k") or 3)
        hits = route_skills(prompt, limit=max(top_k, router_limit))
        top = [h.id for h in hits]
        passed = skill_name in top[:top_k]
        detail = f"expected {skill_name} in top {top_k}"
        results.append(
            CheckResult(skill=skill_name, kind="positive", prompt=prompt, passed=passed, detail=detail, top=top[:top_k])
        )

    for item in _as_list(trigger.get("negative")):
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("prompt") or "")
        owner = str(item.get("owner") or "").strip().lower()
        top_k = int(item.get("top_k") or 5)
        hits = route_skills(prompt, limit=max(top_k, router_limit))
        top = [h.id for h in hits]
        if owner and owner in known:
            owner_in = owner in top[:top_k]
            order_ok = True
            if owner_in and skill_name in top[:top_k]:
                order_ok = top.index(owner) < top.index(skill_name)
            passed = owner_in and order_ok
            detail = f"expected owner {owner} in top {top_k} and before {skill_name}"
        else:
            passed = skill_name not in top[:top_k]
            detail = f"expected {skill_name} NOT in top {top_k}"
        results.append(
            CheckResult(skill=skill_name, kind="negative", prompt=prompt, passed=passed,
                        detail=detail, top=top[:top_k], owner=owner)
        )

    behavioural = _as_list(case.get("evals"))
    if behavioural:
        results.append(
            CheckResult(
                skill=skill_name or "_case_",
                kind="behavioural_pending",
                prompt="",
                passed=True,
                detail=f"{len(behavioural)} behavioural case(s) pending Phase 5 harness",
            )
        )
    return results


def run_suite(*, evals_dir: Path | None = None, skill_filter: str | None = None) -> dict[str, Any]:
    cases = load_cases(evals_dir)
    known = known_skill_ids()
    results: list[CheckResult] = []
    skills_evaluated: list[str] = []
    for case in cases:
        if skill_filter and skill_filter not in ("all", "*"):
            names = {str(case.get("skill_name") or "").lower()}
            if skill_filter.lower() not in names and case.get("_file") != f"{skill_filter}.json":
                continue
        if case.get("skill_name") and case.get("_file") != "router.json":
            skills_evaluated.append(str(case["skill_name"]))
        results.extend(evaluate_case(case, known=known))

    positive = [r for r in results if r.kind == "positive"]
    negative = [r for r in results if r.kind in ("negative", "assertion")]
    pending = [r for r in results if r.kind == "behavioural_pending"]
    pos_pass = sum(1 for r in positive if r.passed)
    neg_pass = sum(1 for r in negative if r.passed)

    report = {
        "suite": "skills",
        "cases_files": len(cases),
        "skills_evaluated": sorted(set(x for x in skills_evaluated if x)),
        "totals": {
            "positive_total": len(positive),
            "positive_passed": pos_pass,
            "negative_total": len(negative),
            "negative_passed": neg_pass,
            "fire_accuracy": round(pos_pass / len(positive), 4) if positive else None,
            "false_fire_pass_rate": round(neg_pass / len(negative), 4) if negative else None,
            "behavioural_pending_cases": len(pending),
        },
        "failures": [r.to_dict() for r in results if not r.passed],
        "results": [r.to_dict() for r in results],
    }
    return report


def format_report(report: dict[str, Any]) -> str:
    t = report["totals"]
    lines = [
        "Skills eval",
        f"  files: {report['cases_files']} | skills: {len(report['skills_evaluated'])}",
        f"  positive: {t['positive_passed']}/{t['positive_total']} ({_pct(t['fire_accuracy'])})",
        f"  negative/assertions: {t['negative_passed']}/{t['negative_total']} ({_pct(t['false_fire_pass_rate'])})",
        f"  behavioural pending: {t['behavioural_pending_cases']}",
    ]
    for fail in report["failures"][:20]:
        lines.append(
            f"  FAIL [{fail['kind']}] {fail['skill']}: {fail['prompt'][:70]!r} → top={fail['top']} ({fail['detail']})"
        )
    return "\n".join(lines)


def _pct(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value) * 100:.1f}%"


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run skill trigger/routing evals")
    parser.add_argument("--evals-dir", default=str(EVALS_DIR))
    parser.add_argument("--skill", default="all")
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run_suite(evals_dir=Path(args.evals_dir), skill_filter=args.skill)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.as_json:
        print(json.dumps(report, indent=None if not args.out else 2))
    else:
        print(format_report(report))
    return 0 if not report["failures"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
