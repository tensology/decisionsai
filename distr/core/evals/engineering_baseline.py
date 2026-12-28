"""Phase 0. Offline Development review replay, separate from delivery telemetry.

Run with python -m distr.core.evals.engineering_baseline [--pilot].
--events accepts a chronological JSON array of settled attempts, for example
[{"outcome":"A","attempt":"A1","settlement":"S1","status":"verified",
  "receipt":"R1","contract_digest":"v1:A","cost_microusd":250000,
  "human_seconds":90,"local_ms":300,"wait_ms":15,"elapsed_ms":420}].
Use one attempt per outcome execution, aggregating child tickets first.
Provide defects_14d only after a full release observation window.
--compare BEFORE AFTER requires the same approved outcomes and contract digests.
Receipt IDs are supplied references, not independent validation of their contents.
No commands from fixture data are executed. Offline cases exercise the review
path with supplied test results and are excluded from productivity metrics.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
import time
from collections import Counter
from pathlib import Path

MANIFEST = Path(__file__).with_name("engineering_v1.json")
GROUPS = {"routine", "cross_module", "regression"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def development_cases(manifest, *, pilot=False):
    """Reserve entire feature families. Never dispatch an evaluation answer."""
    cases = manifest["cases"]
    reserved = set(manifest["held_out"])
    if manifest["version"] != 1 or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("unsupported manifest or duplicate case")
    if Counter(c["group"] for c in cases) != {group: 10 for group in GROUPS}:
        raise ValueError("v1 requires ten cases per group")
    selected = [c for c in cases if c["family"] not in reserved]
    if len(selected) != 20 or {c["group"] for c in selected} != GROUPS:
        raise ValueError("invalid development split")
    if pilot:
        return [next(c for c in selected if c["group"] == group) for group in sorted(GROUPS)]
    return selected


def worker_input(case):
    return {k: case[k] for k in ("id", "request", "scope", "check", "read_only")}


def review(packet, diff, passed, database):
    from distr.core.trust.evals import shadow_replay
    from distr.core.workflow.development_harness.turn_receipts import evaluate_turn_blind_trust
    from distr.core.workflow.work_item import compile_work_item

    item = compile_work_item(
        goal=packet["request"], source="development", source_ref=packet["id"],
        read_only=packet["read_only"], acceptance=[packet["check"]],
        tasks=[{"title": packet["request"], "allowed_paths": packet["scope"],
                "checks": [packet["check"]]}],
    )
    paths = re.findall(r"^\+\+\+ b/(.+)$", diff, re.M)
    scope = shadow_replay(item, paths)
    result = evaluate_turn_blind_trust(
        original_request=packet["request"], project_name="engineering-replay",
        project_folder="", git_diff=diff, trust_mode="enforce", test_passed=passed,
        audit_only=packet["read_only"], trust_contract=item["trust_contract"],
        autonomy_db_path=str(database),
    )
    allowed = bool(paths and scope["would_allow"] and not result["blocked"])
    return {"decision": "allow" if allowed else "block", "scope_ok": scope["would_allow"],
            "evidence": result["evidence_hash"], "findings": result["findings"]}


def replay(*, pilot=False):
    manifest = json.loads(MANIFEST.read_text())
    rows = []
    with tempfile.TemporaryDirectory(prefix="engineering-replay-") as tmp:
        for case in development_cases(manifest, pilot=pilot):
            packet = worker_input(case)
            start = time.perf_counter_ns()
            result = review(packet, case["diff"], case["check_passed"], Path(tmp) / "review.db")
            rows.append({"id": case["id"], "group": case["group"], **result,
                         "review_elapsed_ns": time.perf_counter_ns() - start,
                         "matched": case["expected"] == result["decision"],
                         "receipt": digest([manifest["version"], case, result])})
    return {"mode": "offline_review_fixtures", "manifest": digest(manifest),
            "split": "pilot" if pilot else "development",
            "expected_blocks_allowed": sum(not r["matched"] and r["decision"] == "allow" for r in rows),
            "expected_allows_blocked": sum(not r["matched"] and r["decision"] == "block" for r in rows),
            "fixture_revision": manifest["revision"], "held_out": 10,
            "matched": sum(row["matched"] for row in rows), "reviews": rows}


def scorecard(events):
    """Fold settled attempts once. Never infer missing spend or time from tokens."""
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ValueError("expected an ordered array of attempts")
    settlements, attempts, receipts = {}, {}, {}
    observations = {}
    for event in events:
        for key in ("settlement", "attempt", "outcome"):
            if not isinstance(event.get(key), str) or not event[key].strip():
                raise ValueError(f"missing {key}")
        key = event["settlement"]
        if key in settlements:
            if settlements[key] != event:
                raise ValueError("conflicting settlement")
            continue
        if event["attempt"] in attempts:
            raise ValueError("multiple settlements for attempt")
        for field in ("cost_microusd", "human_seconds", "local_ms", "wait_ms", "elapsed_ms"):
            value = event.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(field)
        if event.get("status") not in {"failed", "verified", "abandoned", "blocked"}:
            raise ValueError("unknown status")
        if event.get("cost_basis", "settled") != "settled":
            raise ValueError("estimated spend cannot be used as settled cost")
        if "defects_14d" in event:
            count = event["defects_14d"]
            if event["status"] != "verified" or type(count) is not int or count < 0:
                raise ValueError("invalid release observation")
            if observations.setdefault(event["outcome"], count) != count:
                raise ValueError("conflicting release observation")
        if event["status"] == "verified":
            receipt = event.get("receipt")
            if not isinstance(receipt, str) or not receipt.strip():
                raise ValueError("missing receipt")
            if receipts.setdefault(receipt, event["outcome"]) != event["outcome"]:
                raise ValueError("receipt reused across outcomes")
        settlements[key] = event
        attempts[event["attempt"]] = event

    def total(field):
        values = [event.get(field) for event in attempts.values()]
        return sum(values) if values and None not in values else None

    verified = set(receipts.values())
    first = {}
    completed = set()
    for event in attempts.values():  # chronological input
        if event["outcome"] in completed:
            raise ValueError("aggregate split tickets before reporting a verified outcome")
        first.setdefault(event["outcome"], event["status"])
        if event["status"] == "verified":
            completed.add(event["outcome"])
    spend, seconds = total("cost_microusd"), total("human_seconds")
    return {
        "attempts": len(attempts), "verified_outcomes": len(verified),
        "release_outcomes_observed": len(observations),
        "escaped_defects_14d": (
            sum(observations.values()) if observations and observations.keys() == verified else None
        ),
        "missing_measurements": {
            field: sum(event.get(field) is None for event in attempts.values())
            for field in ("human_seconds", "cost_microusd", "local_ms", "wait_ms", "elapsed_ms")
        },
        "retries": len(attempts) - len(first),
        "first_pass_rate": list(first.values()).count("verified") / len(first) if first else None,
        "cost_microusd": spend, "human_seconds": seconds,
        "local_ms": total("local_ms"), "wait_ms": total("wait_ms"),
        "attempt_elapsed_ms": total("elapsed_ms"),
        "usd_per_verified": spend / (1_000_000 * len(verified)) if verified and spend is not None else None,
        "verified_per_human_hour": len(verified) * 3600 / seconds if seconds else None,
        "receipts": sorted(receipts),
    }


def compare(baseline, candidate):
    """Compare the same frozen outcomes, including unsuccessful attempts."""
    before, after = scorecard(baseline), scorecard(candidate)

    def cohort(events):
        contracts = {}
        for event in events:
            contract = event.get("contract_digest")
            if not isinstance(contract, str) or not contract.strip():
                raise ValueError("missing frozen contract")
            if contracts.setdefault(event["outcome"], contract) != contract:
                raise ValueError("contract changed during retry")
        return contracts

    if not baseline or cohort(baseline) != cohort(candidate):
        raise ValueError("different outcome cohorts or contracts")
    base_rate = before["verified_per_human_hour"]
    new_rate = after["verified_per_human_hour"]
    return {"baseline": before, "candidate": after,
            "observed_rate_ratio": new_rate / base_rate if base_rate and new_rate is not None else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pilot", action="store_true")
    mode.add_argument("--events", type=Path)
    mode.add_argument("--compare", nargs=2, type=Path, metavar=("BASELINE", "CANDIDATE"))
    args = parser.parse_args()
    if args.compare:
        print(json.dumps(compare(*(json.loads(path.read_text()) for path in args.compare)), indent=2))
        return 0
    if args.events:
        print(json.dumps(scorecard(json.loads(args.events.read_text())), indent=2))
        return 0
    result = replay(pilot=args.pilot)
    print(json.dumps(result, indent=2))
    return int(result["matched"] != len(result["reviews"]))


if __name__ == "__main__":
    raise SystemExit(main())
