"""Coordinator-only paired evaluation. Never send the manifest or observations to a route."""
import json
import random
import statistics
from collections import defaultdict

from .engineering_baseline import MANIFEST, compare, digest, worker_input


def reserve(cases):
    """Extend v1 without changing its digest or reusing any of its feature families."""
    original = json.loads(MANIFEST.read_text())["cases"]
    families = {c["family"] for c in original}
    requests = {" ".join(c["request"].casefold().split()) for c in original}
    ids = {c["id"] for c in original}
    packets = []
    for case in cases:
        family = case["family"].strip().casefold()
        packet = worker_input(case)
        if (not family or family in families or packet["id"] in ids
                or not all(isinstance(packet[k], str) and packet[k].strip() for k in ("request", "id", "check"))
                or not isinstance(packet["scope"], list) or not packet["scope"]
                or not all(isinstance(path, str) for path in packet["scope"])
                or type(packet["read_only"]) is not bool):
            raise ValueError("invalid or repeated holdout")
        request = " ".join(packet["request"].casefold().split())
        if request in requests:
            raise ValueError("repeated holdout request")
        requests.add(request)
        ids.add(packet["id"])
        families.add(family)
        packets.append((family, packet))
    return packets


def paired_report(rows, spec):
    """Resample matched families, keeping all retries and their charges together."""
    arms = [[], []]
    costs = defaultdict(lambda: [0, 0])
    critical = [set(), set()]
    incomplete = False
    ids = set()
    for row in rows:
        case = row["id"]
        for index, arm in enumerate(row["arms"]):
            if not arm:
                raise ValueError("missing paired result")
            for event in arm:
                for field in ("attempt", "settlement", "receipt"):
                    if event.get(field):
                        key = (field, event[field])
                        if key in ids:
                            raise ValueError("repeated observation")
                        ids.add(key)
                if type(event.get("critical_miss")) is not bool:
                    raise ValueError("missing critical observation")
                if event["critical_miss"]:
                    critical[index].add(case)
                if event["status"] == "verified" and "defects_14d" not in event:
                    incomplete = True
                costs[case][index] += event.get("cost_microusd") or 0
                arms[index].append(dict(event, outcome=case, contract_digest=row["contract"]))
    summary = compare(*arms)
    a, b = summary["baseline"], summary["candidate"]
    n = len(costs)
    reasons = []
    savings = interval = variation = total = None
    if n < spec["minimum"]:
        reasons.append("insufficient unseen pairs")
    if critical[1] - critical[0]:
        reasons.append("new critical miss")
    if b["verified_outcomes"] < a["verified_outcomes"] or not a["verified_outcomes"]:
        reasons.append("insufficient verified outcomes")
    if incomplete or any(x["human_seconds"] is None for x in (a, b)):
        reasons.append("missing follow-up")
    if (b["escaped_defects_14d"] or 0) > (a["escaped_defects_14d"] or 0):
        reasons.append("additional escaped defects")
    if not a["cost_microusd"] or b["cost_microusd"] is None:
        reasons.append("missing cost or zero baseline")
    else:
        total = a["cost_microusd"] + b["cost_microusd"]
        if total > spec["maximum"]:
            reasons.append("cost cap")
        pairs = list(costs.values())
        savings = 1 - b["cost_microusd"] / a["cost_microusd"]
        variation = statistics.pstdev(x-y for x, y in pairs)
        rng = random.Random(812)
        samples = []
        for _ in range(2000):
            left, right = zip(*rng.choices(pairs, k=n))
            if sum(left):
                samples.append(1 - sum(right) / sum(left))
        if len(samples) == 2000:
            samples.sort()
            interval = [samples[49], samples[1950]]
        if not interval or min(savings, interval[0]) < spec["saving"]:
            reasons.append("inconclusive savings")
    return dict(**summary, matched=n, savings=savings, savings_ci95=interval,
                paired_cost_sd=variation, total_microusd=total, critical_misses=list(map(len, critical)),
                qualified=not reasons, reasons=reasons)


def evaluate(store, key, cases, run, *, verify_observation=None):
    """Trusted coordinator runner enforces its per-arm quote, returning settled attempts.

    Commit exposure before dispatch. Interruptions burn the batch, never re-open it.
    """
    spec = store.frozen(key)
    simulated = spec["scope"]["simulation"]
    if not simulated and not callable(verify_observation):
        raise ValueError("independent observation verifier required")
    packets = reserve(cases)
    if len(packets) < spec["minimum"]:
        raise ValueError("replenish unseen reserve")
    limit = spec["maximum"] // (2 * len(packets))
    if not limit:
        raise ValueError("insufficient experiment budget")
    store.consume(key, packets)
    rows = []
    for i, (family, packet) in enumerate(packets):
        row = dict(id=packet["id"], contract=digest(packet), family=family, arms=[None, None])
        for arm in ((0, 1) if i % 2 else (1, 0)):
            policy = spec["challenger" if arm else "incumbent"]
            events = json.loads(json.dumps(run(json.loads(json.dumps(packet)), dict(policy), limit)))
            if not simulated:
                for event in events:
                    if (event.get("basis") != "observed" or not event.get("actual_model")
                            or event.get("policy_version") != policy["version"]
                            or event.get("contract_digest") != row["contract"]
                            or verify_observation(key, row["contract"], policy["version"], dict(event)) is not True):
                        raise ValueError("unverified observation")
            spent = sum(e.get("cost_microusd") or 0 for e in events)
            if spent > limit:
                raise ValueError("arm exceeded approved quote")
            row["arms"][arm] = events
        rows.append(row)
    report = paired_report(rows, spec)
    store.finish(key, rows, report)
    return report
